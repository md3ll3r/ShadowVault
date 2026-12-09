"""Windows Volume Shadow Copy Service (VSS) management via WMI/CIM and vssadmin."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, List, Optional

from .config import is_admin
from .drives import normalize_drive_letter

logger = logging.getLogger("shadowvault.vss")


class VSSError(RuntimeError):
    """Raised when a Volume Shadow Copy Service operation fails."""


@dataclass
class ShadowCopy:
    shadow_id: str  # e.g. "{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}"
    device_object: str  # e.g. "\\?\GLOBALROOT\Device\HarddiskVolumeShadowCopy12"
    volume_name: str  # e.g. "\\?\Volume{...}\"
    install_date: str = ""
    originating_machine: str = ""
    persistent: bool = False


class VSSManager:
    """Create, list, and delete Windows VSS snapshots for hot volume imaging."""

    def __init__(self, runner=None) -> None:
        # runner allows dependency injection in unit tests
        self._runner = runner or self._default_run

    @staticmethod
    def _default_run(cmd: List[str], timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _run_ps(self, script: str, timeout: int = 120) -> str:
        cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ]
        res = self._runner(cmd, timeout=timeout)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Unknown PowerShell error").strip()
            raise VSSError(err)
        return (res.stdout or "").strip()

    def get_service_status(self) -> str:
        """Return the Windows VSS service status (Running, Stopped, Unknown)."""
        if os.name != "nt":
            return "Unavailable (non-Windows)"
        try:
            out = self._run_ps("(Get-Service -Name VSS -ErrorAction Stop).Status.ToString()", timeout=10)
            return out or "Unknown"
        except Exception:
            return "Unknown"

    def create_snapshot(self, drive_letter: str) -> ShadowCopy:
        """Create a ClientAccessible VSS snapshot for the given drive (e.g., 'C:')."""
        if os.name != "nt" and self._runner == self._default_run:
            raise VSSError("VSS snapshots are only supported on Windows.")
        if self._runner == self._default_run and not is_admin():
            raise VSSError(
                "Administrator privileges are required to create a VSS shadow copy. "
                "Please restart ShadowVault as Administrator."
            )

        vol = f"{normalize_drive_letter(drive_letter)}\\"
        logger.info("Creating VSS shadow copy for %s", vol)

        ps_script = (
            "$ErrorActionPreference = 'Stop'; "
            f"$res = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create "
            f"-Arguments @{{ Volume = '{vol}'; Context = 'ClientAccessible' }}; "
            "if ($res.ReturnValue -ne 0) { "
            "  throw \"Win32_ShadowCopy.Create failed with ReturnValue=$($res.ReturnValue)\" "
            "}; "
            "$id = $res.ShadowID; "
            "$sc = Get-CimInstance Win32_ShadowCopy | Where-Object { $_.ID -eq $id } | Select-Object -First 1; "
            "if (-not $sc) { throw \"Shadow copy $id created but could not be queried.\" }; "
            "[PSCustomObject]@{ "
            "  ShadowID = $sc.ID; "
            "  DeviceObject = $sc.DeviceObject; "
            "  VolumeName = $sc.VolumeName; "
            "  InstallDate = [string]$sc.InstallDate; "
            "  OriginatingMachine = [string]$sc.OriginatingMachine; "
            "  Persistent = [bool]$sc.Persistent "
            "} | ConvertTo-Json -Compress"
        )
        raw = self._run_ps(ps_script, timeout=180)
        if not raw:
            raise VSSError("VSS Create returned empty output.")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise VSSError(f"Failed to parse VSS Create output: {raw!r}") from exc

        shadow = ShadowCopy(
            shadow_id=str(data.get("ShadowID", "")),
            device_object=str(data.get("DeviceObject", "")),
            volume_name=str(data.get("VolumeName", "")),
            install_date=str(data.get("InstallDate", "")),
            originating_machine=str(data.get("OriginatingMachine", "")),
            persistent=bool(data.get("Persistent", False)),
        )
        if not shadow.shadow_id or not shadow.device_object:
            raise VSSError(f"Incomplete VSS snapshot metadata returned: {data!r}")

        logger.info("Created VSS snapshot %s -> %s", shadow.shadow_id, shadow.device_object)
        return shadow

    def delete_snapshot(self, shadow_id: str) -> None:
        """Delete a VSS shadow copy by its ShadowID."""
        cleaned_id = shadow_id.strip()
        if not cleaned_id:
            return
        logger.info("Deleting VSS snapshot %s", cleaned_id)
        try:
            ps_script = (
                "$ErrorActionPreference = 'Stop'; "
                f"$sc = Get-CimInstance Win32_ShadowCopy | Where-Object {{ $_.ID -eq '{cleaned_id}' }}; "
                "if ($sc) { $sc | Remove-CimInstance }"
            )
            self._run_ps(ps_script, timeout=60)
            logger.info("Deleted VSS snapshot %s via CIM", cleaned_id)
        except VSSError as cim_err:
            logger.warning("CIM shadow deletion failed (%s), falling back to vssadmin", cim_err)
            res = self._runner(
                ["vssadmin", "delete", "shadows", f"/Shadow={cleaned_id}", "/Quiet"],
                timeout=60,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or str(cim_err)).strip()
                raise VSSError(f"Failed to delete snapshot {cleaned_id}: {err}")

    def list_snapshots(self) -> List[ShadowCopy]:
        """List all existing VSS shadow copies on the system."""
        if os.name != "nt" and self._runner == self._default_run:
            return []
        ps_script = (
            "$items = @(Get-CimInstance Win32_ShadowCopy -ErrorAction SilentlyContinue | "
            "ForEach-Object { [PSCustomObject]@{ "
            "  ShadowID = $_.ID; "
            "  DeviceObject = $_.DeviceObject; "
            "  VolumeName = $_.VolumeName; "
            "  InstallDate = [string]$_.InstallDate; "
            "  OriginatingMachine = [string]$_.OriginatingMachine; "
            "  Persistent = [bool]$_.Persistent "
            "} }); "
            "if ($items.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $items -Compress }"
        )
        raw = self._run_ps(ps_script, timeout=30)
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return [
            ShadowCopy(
                shadow_id=str(item.get("ShadowID", "")),
                device_object=str(item.get("DeviceObject", "")),
                volume_name=str(item.get("VolumeName", "")),
                install_date=str(item.get("InstallDate", "")),
                originating_machine=str(item.get("OriginatingMachine", "")),
                persistent=bool(item.get("Persistent", False)),
            )
            for item in data
            if isinstance(item, dict) and item.get("ShadowID")
        ]

    def get_shadow_storage_summary(self) -> str:
        """Return `vssadmin list shadowstorage` text output."""
        if os.name != "nt" and self._runner == self._default_run:
            return "Unavailable on non-Windows."
        res = self._runner(["vssadmin", "list", "shadowstorage"], timeout=30)
        return (res.stdout or res.stderr or "").strip()

    @contextmanager
    def snapshot_context(self, drive_letter: str) -> Iterator[ShadowCopy]:
        """Context manager that creates a VSS snapshot and guarantees cleanup."""
        shadow = self.create_snapshot(drive_letter)
        try:
            yield shadow
        finally:
            try:
                self.delete_snapshot(shadow.shadow_id)
            except Exception as exc:
                logger.error("Failed to clean up VSS snapshot %s: %s", shadow.shadow_id, exc)

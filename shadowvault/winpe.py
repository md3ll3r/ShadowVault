"""WinPE/WinRE detection, disk layout capture, and Windows bootloader repair."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from .drives import normalize_drive_letter

logger = logging.getLogger("shadowvault.winpe")


class BootRepairError(RuntimeError):
    """Raised when Windows bootloader repair (`bcdboot`) fails."""


def is_winpe() -> bool:
    """Return True if currently running inside Windows PE / Windows RE."""
    if os.name != "nt":
        return False
    # Official Microsoft indicator: HKLM\SYSTEM\CurrentControlSet\Control\MiniNT
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\MiniNT"
        ):
            return True
    except OSError:
        pass

    sys_drive = os.environ.get("SystemDrive", "").upper()
    if sys_drive == "X:" and Path(r"X:\Windows\System32\wpeinit.exe").exists():
        return True
    return False


def capture_disk_layout(drive_letter: str, runner=None) -> Dict[str, Any]:
    """Capture the parent disk's partition table (GPT/MBR + partitions) for bare-metal metadata."""
    if os.name != "nt" and runner is None:
        return {}
    letter = normalize_drive_letter(drive_letter)[0]
    run_fn = runner or _default_run
    ps = (
        f"$p = Get-Partition -DriveLetter '{letter}' -ErrorAction Stop; "
        "$d = Get-Disk -Number $p.DiskNumber -ErrorAction Stop; "
        "$parts = @(Get-Partition -DiskNumber $d.Number | Sort-Object PartitionNumber | ForEach-Object { "
        "  [PSCustomObject]@{ "
        "    PartitionNumber = $_.PartitionNumber; "
        "    DriveLetter = [string]$_.DriveLetter; "
        "    Type = [string]$_.Type; "
        "    GptType = [string]$_.GptType; "
        "    Offset = [int64]$_.Offset; "
        "    Size = [int64]$_.Size; "
        "    IsBoot = [bool]$_.IsBoot; "
        "    IsSystem = [bool]$_.IsSystem; "
        "    IsActive = [bool]$_.IsActive "
        "  } "
        "}); "
        "[PSCustomObject]@{ "
        "  DiskNumber = $d.Number; "
        "  FriendlyName = [string]$d.FriendlyName; "
        "  PartitionStyle = [string]$d.PartitionStyle; "
        "  Size = [int64]$d.Size; "
        "  Partitions = $parts "
        "} | ConvertTo-Json -Depth 4 -Compress"
    )
    try:
        res = run_fn(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            timeout=20,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            return {}
        return json.loads(res.stdout)
    except Exception as exc:
        logger.debug("Could not capture disk layout for %s: %s", drive_letter, exc)
        return {}


def repair_bootloader(
    target_windows_drive: str,
    *,
    efi_drive: Optional[str] = None,
    firmware: str = "ALL",
    runner=None,
) -> str:
    """Run `bcdboot` to rebuild UEFI/BIOS boot files for a restored Windows volume."""
    target = normalize_drive_letter(target_windows_drive)
    win_dir = f"{target}\\Windows"
    run_fn = runner or _default_run

    if runner is None and not Path(win_dir).exists():
        raise BootRepairError(
            f"Windows directory not found at {win_dir}. "
            "Ensure the restored volume contains a Windows installation before repairing boot files."
        )

    fw = firmware.upper().strip()
    if fw not in ("UEFI", "BIOS", "ALL"):
        raise BootRepairError(f"Invalid firmware mode {firmware!r}; use UEFI, BIOS, or ALL.")

    cmd = ["bcdboot", win_dir]
    if efi_drive:
        efi = normalize_drive_letter(efi_drive)
        cmd += ["/s", efi, "/f", fw]

    logger.info("Running bootloader repair: %s", " ".join(cmd))
    res = run_fn(cmd, timeout=60)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "bcdboot failed").strip()
        raise BootRepairError(f"Bootloader repair failed: {err}")
    return (res.stdout or "Boot files successfully created.").strip()


def _default_run(cmd: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

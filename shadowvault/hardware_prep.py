"""Offline Dissimilar-Hardware Prep (DISM + SYSTEM hive) and Sysprep helpers."""

from __future__ import annotations

import logging
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from .bitlocker import BitLockerManager
from .config import is_admin
from .drives import get_system_drive, normalize_drive_letter
from .winpe import is_winpe, repair_bootloader

logger = logging.getLogger("shadowvault.hardware_prep")

OFFLINE_HIVE_KEY = r"HKLM\SV_OFFLINE_SYS"

# Built-in Windows generic storage controller drivers to set to BOOT_START (Start=0)
GENERIC_BOOT_STORAGE_SERVICES = (
    "storahci",
    "stornvme",
    "pciide",
    "intelide",
    "iaStorV",
    "nvraid",
)


class HardwarePrepError(RuntimeError):
    """Raised when offline dissimilar-hardware preparation fails."""


class SysprepError(RuntimeError):
    """Raised when Sysprep preflight or execution fails."""


@dataclass
class HardwarePrepReport:
    target_drive: str
    control_set: str
    services_enabled: List[str] = field(default_factory=list)
    drivers_injected: bool = False
    mounted_devices_cleared: bool = False
    boot_repaired: bool = False
    notes: List[str] = field(default_factory=list)


@dataclass
class SysprepPreflightResult:
    ready: bool
    sysprep_exe_found: bool
    is_admin: bool
    image_state: str
    bitlocker_status: str
    warnings: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)


def _default_run(cmd: List[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class HardwarePrepManager:
    """Prepare a restored offline Windows volume to boot on dissimilar hardware.

    Steps performed offline:
    1. Injects new hardware storage/chipset `.inf` drivers offline via DISM.
    2. Loads the offline `SYSTEM` registry hive (`reg load`) and sets built-in
       generic storage drivers (`storahci`, `stornvme`, etc.) to `BOOT_START` (0).
    3. Optionally clears stale `MountedDevices` entries.
    4. Optionally repairs UEFI/BIOS boot files via `bcdboot`.
    """

    def __init__(self, runner=None) -> None:
        self._runner = runner or _default_run

    def prepare_dissimilar_hardware(
        self,
        target_drive: str,
        *,
        drivers_dir: Optional[Path] = None,
        force_unsigned: bool = False,
        enable_generic_storage: bool = True,
        clear_mounted_devices: bool = False,
        repair_boot: bool = True,
        efi_drive: Optional[str] = None,
        firmware: str = "ALL",
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> HardwarePrepReport:
        target = normalize_drive_letter(target_drive)
        sys_drive = get_system_drive()

        if self._runner == _default_run:
            if not is_admin():
                raise HardwarePrepError(
                    "Administrator privileges are required for offline dissimilar-hardware prep."
                )
            if target == sys_drive:
                raise HardwarePrepError(
                    f"Cannot run offline hardware prep on the active running OS drive ({sys_drive}). "
                    "Boot from your ShadowVault Rescue USB (WinPE) to modify an offline OS volume."
                )

        hive_path = Path(f"{target}\\Windows\\System32\\config\\SYSTEM")
        if self._runner == _default_run and not hive_path.exists():
            raise HardwarePrepError(
                f"Offline Windows SYSTEM registry hive not found at {hive_path}. "
                "Verify that the target volume contains a restored Windows installation."
            )

        def _log(msg: str) -> None:
            logger.info(msg)
            if progress_cb:
                progress_cb(msg)

        report = HardwarePrepReport(target_drive=target, control_set="ControlSet001")

        # 1. Offline DISM driver injection
        if drivers_dir is not None:
            drv_path = Path(drivers_dir)
            if self._runner == _default_run and not drv_path.exists():
                raise HardwarePrepError(f"Drivers folder does not exist: {drv_path}")
            _log(f"Injecting offline drivers from {drv_path} into {target}\\ via DISM...")
            dism_cmd = [
                "dism",
                f"/Image:{target}\\",
                "/Add-Driver",
                f"/Driver:{drv_path}",
                "/Recurse",
            ]
            if force_unsigned:
                dism_cmd.append("/ForceUnsigned")
            res = self._runner(dism_cmd, timeout=600)
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "DISM /Add-Driver failed").strip()
                raise HardwarePrepError(f"Offline driver injection failed: {err}")
            report.drivers_injected = True
            report.notes.append(f"Injected drivers from {drv_path}")

        # 2. Offline SYSTEM registry hive storage prep
        if enable_generic_storage or clear_mounted_devices:
            _log(f"Loading offline SYSTEM registry hive from {hive_path}...")
            load_res = self._runner(["reg", "load", OFFLINE_HIVE_KEY, str(hive_path)], timeout=30)
            if load_res.returncode != 0:
                err = (load_res.stderr or load_res.stdout or "reg load failed").strip()
                raise HardwarePrepError(f"Failed to load offline SYSTEM hive: {err}")

            try:
                control_set = self._detect_control_set()
                report.control_set = control_set
                _log(f"Active offline ControlSet detected: {control_set}")

                if enable_generic_storage:
                    for svc in GENERIC_BOOT_STORAGE_SERVICES:
                        svc_key = f"{OFFLINE_HIVE_KEY}\\{control_set}\\Services\\{svc}"
                        q = self._runner(["reg", "query", svc_key], timeout=15)
                        if q.returncode != 0:
                            continue
                        s = self._runner(
                            [
                                "reg",
                                "add",
                                svc_key,
                                "/v",
                                "Start",
                                "/t",
                                "REG_DWORD",
                                "/d",
                                "0",
                                "/f",
                            ],
                            timeout=15,
                        )
                        if s.returncode == 0:
                            report.services_enabled.append(svc)
                            _log(f"Enabled BOOT_START (Start=0) for {svc}")

                if clear_mounted_devices:
                    _log("Clearing stale MountedDevices entries for clean drive-letter reassignment...")
                    md_res = self._runner(
                        ["reg", "delete", f"{OFFLINE_HIVE_KEY}\\MountedDevices", "/va", "/f"],
                        timeout=15,
                    )
                    if md_res.returncode == 0:
                        report.mounted_devices_cleared = True
            finally:
                _log("Unloading offline SYSTEM registry hive...")
                self._runner(["reg", "unload", OFFLINE_HIVE_KEY], timeout=30)

        # 3. Bootloader repair
        if repair_boot:
            _log(f"Repairing UEFI/BIOS bootloader for {target}\\Windows via bcdboot...")
            out = repair_bootloader(
                target,
                efi_drive=efi_drive,
                firmware=firmware,
                runner=None if self._runner == _default_run else self._runner,
            )
            report.boot_repaired = True
            report.notes.append(out)

        _log(
            f"Dissimilar hardware prep complete on {target}: enabled {len(report.services_enabled)} boot storage drivers"
            + (", injected custom drivers" if report.drivers_injected else "")
            + (", repaired bootloader" if report.boot_repaired else "")
            + "."
        )
        return report

    def _detect_control_set(self) -> str:
        res = self._runner(["reg", "query", f"{OFFLINE_HIVE_KEY}\\Select", "/v", "Current"], timeout=15)
        if res.returncode == 0 and res.stdout:
            m = re.search(r"Current\s+REG_DWORD\s+0x([0-9a-fA-F]+)", res.stdout)
            if m:
                num = int(m.group(1), 16)
                return f"ControlSet{num:03d}"
        return "ControlSet001"


class SysprepManager:
    """Pre-image Sysprep helper for creating generalized golden images."""

    SYSPREP_EXE = Path(r"C:\Windows\System32\Sysprep\sysprep.exe")

    def __init__(self, runner=None, bitlocker_manager: Optional[BitLockerManager] = None) -> None:
        self._runner = runner or _default_run
        self._bl = bitlocker_manager or BitLockerManager(runner=runner)

    def preflight_check(self) -> SysprepPreflightResult:
        """Inspect whether the live Windows PC is ready for `sysprep /generalize`."""
        admin = is_admin() if self._runner == _default_run else True
        exe_found = self.SYSPREP_EXE.exists() if self._runner == _default_run else True
        warnings: List[str] = []
        blockers: List[str] = []

        if is_winpe():
            blockers.append("Sysprep cannot run inside WinPE; use Offline Hardware Prep instead.")
        if not admin:
            blockers.append("Administrator privileges are required to run Sysprep.")
        if not exe_found:
            blockers.append(f"Sysprep executable not found at {self.SYSPREP_EXE}.")

        image_state = "Unknown"
        q = self._runner(
            [
                "reg",
                "query",
                r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Setup\State",
                "/v",
                "ImageState",
            ],
            timeout=15,
        )
        if q.returncode == 0 and q.stdout:
            m = re.search(r"ImageState\s+REG_SZ\s+(.+)", q.stdout)
            if m:
                image_state = m.group(1).strip()
        if image_state not in ("Unknown", "IMAGE_STATE_COMPLETE"):
            warnings.append(f"Windows ImageState is '{image_state}' (expected IMAGE_STATE_COMPLETE).")

        sys_drive = get_system_drive()
        bl_info = self._bl.get_status(sys_drive)
        if bl_info.is_encrypted:
            warnings.append(
                f"BitLocker is active ({bl_info.badge}) on {sys_drive}. "
                "Decrypt or suspend BitLocker before generalizing a golden image."
            )

        warnings.append(
            "Note: Sysprep /generalize resets hardware bindings and runs Windows OOBE on next boot. "
            "After Sysprep shuts down the PC, boot from your ShadowVault Rescue USB to capture the clean image."
        )

        return SysprepPreflightResult(
            ready=(len(blockers) == 0),
            sysprep_exe_found=exe_found,
            is_admin=admin,
            image_state=image_state,
            bitlocker_status=bl_info.badge,
            warnings=warnings,
            blockers=blockers,
        )

    @staticmethod
    def generate_unattend_xml(
        output_path: Path,
        *,
        persist_all_device_installs: bool = False,
        skip_machine_oobe: bool = False,
    ) -> Path:
        """Generate a valid Microsoft Sysprep `unattend.xml` file."""
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        persist_val = "true" if persist_all_device_installs else "false"
        oobe_block = ""
        if skip_machine_oobe:
            oobe_block = (
                '  <settings pass="oobeSystem">\n'
                '    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" '
                'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
                "      <OOBE>\n"
                "        <HideEULAPage>true</HideEULAPage>\n"
                "        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>\n"
                "        <ProtectYourPC>3</ProtectYourPC>\n"
                "      </OOBE>\n"
                "    </component>\n"
                "  </settings>\n"
            )

        xml_content = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<unattend xmlns="urn:schemas-microsoft-com:unattend">\n'
            '  <settings pass="generalize">\n'
            '    <component name="Microsoft-Windows-PnpSysprep" processorArchitecture="amd64" '
            'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
            f"      <PersistAllDeviceInstalls>{persist_val}</PersistAllDeviceInstalls>\n"
            "      <DoNotCleanUpNonPresentDevices>false</DoNotCleanUpNonPresentDevices>\n"
            "    </component>\n"
            "  </settings>\n"
            f"{oobe_block}"
            "</unattend>\n"
        )
        ET.fromstring(xml_content)
        output_path.write_text(xml_content, encoding="utf-8")
        return output_path

    def build_sysprep_cmd(
        self,
        *,
        mode: str = "oobe",
        generalize: bool = True,
        action: str = "shutdown",
        unattend_path: Optional[Path] = None,
    ) -> List[str]:
        mode_l = mode.lower().strip()
        if mode_l not in ("oobe", "audit"):
            raise SysprepError(f"Invalid Sysprep mode {mode!r}; use 'oobe' or 'audit'.")
        action_l = action.lower().strip()
        if action_l not in ("shutdown", "reboot", "quit"):
            raise SysprepError(f"Invalid Sysprep action {action!r}; use 'shutdown', 'reboot', or 'quit'.")

        cmd = [str(self.SYSPREP_EXE), f"/{mode_l}"]
        if generalize:
            cmd.append("/generalize")
        cmd.append(f"/{action_l}")
        if unattend_path is not None:
            cmd.append(f"/unattend:{Path(unattend_path).resolve()}")
        return cmd

    def run_sysprep(
        self,
        *,
        mode: str = "oobe",
        generalize: bool = True,
        action: str = "shutdown",
        unattend_path: Optional[Path] = None,
        dry_run: bool = False,
    ) -> List[str]:
        cmd = self.build_sysprep_cmd(
            mode=mode, generalize=generalize, action=action, unattend_path=unattend_path
        )
        if dry_run:
            return cmd

        preflight = self.preflight_check()
        if not preflight.ready:
            raise SysprepError("Sysprep pre-flight failed: " + "; ".join(preflight.blockers))

        logger.info("Launching Sysprep: %s", " ".join(cmd))
        res = self._runner(cmd, timeout=300)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Sysprep exited with an error").strip()
            raise SysprepError(err)
        return cmd

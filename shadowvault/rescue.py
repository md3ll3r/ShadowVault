"""Bootable WinRE/WinPE Rescue USB & ISO builder."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from .config import is_admin

logger = logging.getLogger("shadowvault.rescue")


class RescueBuildError(RuntimeError):
    """Raised when building Rescue Media fails."""


@dataclass
class BootImageSource:
    kind: str  # "WinRE" | "ADK-WinPE" | "Custom"
    path: str
    bitlocker_native: bool
    notes: str = ""


@dataclass
class USBDriveInfo:
    disk_number: int
    friendly_name: str
    size_bytes: int
    drive_letters: List[str]
    partition_style: str = ""

    @property
    def display_name(self) -> str:
        letters = ", ".join(self.drive_letters) if self.drive_letters else "Unassigned"
        gb = self.size_bytes / (1024 ** 3)
        return f"Disk {self.disk_number}: {self.friendly_name} ({gb:.1f} GiB) [{letters}]"


def _default_run(cmd: List[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def parse_reagentc_winre_location(output: str) -> Optional[str]:
    """Parse `reagentc /info` stdout for `Windows RE location:` path."""
    for line in output.splitlines():
        if "windows re location" in line.lower() and ":" in line:
            _, val = line.split(":", 1)
            loc = val.strip()
            if loc and loc.lower() not in ("none", ""):
                return f"{loc.rstrip('\\')}\\Winre.wim"
    return None


def build_usb_diskpart_script(
    disk_number: int,
    disk_size_bytes: int,
    boot_letter: str = "S",
    data_letter: str = "T",
) -> str:
    """Generate a safe DiskPart script for a UEFI + BIOS bootable USB drive.

    - Drives <= 32 GiB: single FAT32 active partition.
    - Drives > 32 GiB: 2 GiB FAT32 active boot partition + NTFS data partition
      (so large >4 GiB `.svimg` backups can live on the same Rescue USB).
    """
    if disk_number < 0:
        raise RescueBuildError(f"Invalid USB disk number: {disk_number}")
    boot_l = boot_letter.strip().upper().rstrip(":\\")[0]
    data_l = data_letter.strip().upper().rstrip(":\\")[0]

    thirty_two_gib = 32 * 1024 * 1024 * 1024
    if disk_size_bytes > thirty_two_gib:
        return (
            f"select disk {disk_number}\n"
            "clean\n"
            "convert mbr\n"
            "create partition primary size=2048\n"
            'format fs=fat32 quick label="SHADOWBOOT"\n'
            "active\n"
            f"assign letter={boot_l}\n"
            "create partition primary\n"
            'format fs=ntfs quick label="SHADOWDATA"\n'
            f"assign letter={data_l}\n"
            "exit\n"
        )
    return (
        f"select disk {disk_number}\n"
        "clean\n"
        "convert mbr\n"
        "create partition primary\n"
        'format fs=fat32 quick label="SHADOWBOOT"\n'
        "active\n"
        f"assign letter={boot_l}\n"
        "exit\n"
    )


def generate_winpeshl_ini() -> str:
    """Override WinRE's default recenv.exe launcher so boot.wim launches ShadowVault directly."""
    return (
        "[LaunchApps]\r\n"
        "%SYSTEMDRIVE%\\Windows\\System32\\cmd.exe, /k %SYSTEMDRIVE%\\Windows\\System32\\startnet.cmd\r\n"
    )


def generate_startnet_cmd() -> str:
    """Generate WinPE `startnet.cmd` to initialize hardware and launch ShadowVault Rescue."""
    return (
        "@echo off\r\n"
        "title ShadowVault Rescue Environment\r\n"
        "echo ============================================================\r\n"
        "echo   ShadowVault Rescue Environment (WinRE / WinPE)\r\n"
        "echo   Initializing storage, USB, and BitLocker services...\r\n"
        "echo ============================================================\r\n"
        "wpeinit\r\n"
        "if exist X:\\ShadowVault\\ShadowVaultRescue.exe (\r\n"
        "  X:\\ShadowVault\\ShadowVaultRescue.exe\r\n"
        ") else if exist X:\\ShadowVault\\python\\python.exe (\r\n"
        "  set PYTHONPATH=X:\\ShadowVault\r\n"
        "  X:\\ShadowVault\\python\\python.exe -m shadowvault rescue-shell\r\n"
        ") else if exist X:\\ShadowVault\\ShadowVault.exe (\r\n"
        "  echo Launching ShadowVault UI...\r\n"
        "  start \"ShadowVault\" /wait X:\\ShadowVault\\ShadowVault.exe gui\r\n"
        ") else (\r\n"
        "  echo [ShadowVault] ShadowVaultRescue.exe was not found in X:\\ShadowVault.\r\n"
        "  echo Run build_exe.ps1 first to generate dist\\ShadowVaultRescue.exe.\r\n"
        ")\r\n"
        "cmd.exe\r\n"
    )


class RescueMediaBuilder:
    """Build a bootable WinRE/WinPE Rescue USB or ISO with ShadowVault + BitLocker support."""

    def __init__(self, project_root: Optional[Path] = None, runner=None) -> None:
        self.project_root = (
            Path(project_root) if project_root else Path(__file__).resolve().parent.parent
        )
        self._runner = runner or _default_run

    def find_boot_image_sources(self) -> List[BootImageSource]:
        """Locate available WinRE (`winre.wim`) or Windows ADK (`winpe.wim`) base images."""
        sources: List[BootImageSource] = []

        # 1. Query `reagentc /info` for active Recovery Partition winre.wim
        if os.name == "nt" or self._runner != _default_run:
            try:
                res = self._runner(["reagentc", "/info"], timeout=15)
                if res.returncode == 0 and res.stdout:
                    loc = parse_reagentc_winre_location(res.stdout)
                    if loc:
                        sources.append(
                            BootImageSource(
                                kind="WinRE",
                                path=loc,
                                bitlocker_native=True,
                                notes="Built-in Windows Recovery Environment (includes BitLocker manage-bde).",
                            )
                        )
            except Exception:
                pass

        # 2. Local Recovery fallback
        local_winre = Path(r"C:\Windows\System32\Recovery\Winre.wim")
        if local_winre.exists():
            sources.append(
                BootImageSource(
                    kind="WinRE",
                    path=str(local_winre),
                    bitlocker_native=True,
                    notes="Local System32 Recovery Winre.wim (includes BitLocker manage-bde).",
                )
            )

        # 3. Windows ADK WinPE add-on
        adk_candidates = [
            Path(r"C:\Program Files (x86)\Windows Kits\10\Assessment and Deployment Kit\Windows Preinstallation Environment\amd64\en-us\winpe.wim"),
            Path(r"C:\Program Files\Windows Kits\10\Assessment and Deployment Kit\Windows Preinstallation Environment\amd64\en-us\winpe.wim"),
        ]
        for p in adk_candidates:
            if p.exists():
                sources.append(
                    BootImageSource(
                        kind="ADK-WinPE",
                        path=str(p),
                        bitlocker_native=False,
                        notes="Windows ADK WinPE (BitLocker requires WinPE-SecureStartup package).",
                    )
                )

        return sources

    def find_rescue_exe(self) -> Optional[Path]:
        """Locate Tkinter-free console `ShadowVaultRescue.exe` for WinPE/WinRE."""
        candidates: List[Path] = []
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            candidates.append(exe_dir / "ShadowVaultRescue.exe")
        candidates.extend(
            [
                self.project_root / "dist" / "ShadowVaultRescue.exe",
                Path.cwd() / "dist" / "ShadowVaultRescue.exe",
                self.project_root / "ShadowVaultRescue.exe",
            ]
        )
        for c in candidates:
            if c.exists():
                return c
        return None

    def find_standalone_exe(self) -> Optional[Path]:
        """Locate standalone `ShadowVault.exe` to embed directly into WinPE boot.wim."""
        if getattr(sys, "frozen", False):
            exe = Path(sys.executable)
            if exe.exists() and exe.suffix.lower() == ".exe":
                return exe
        candidates = [
            self.project_root / "dist" / "ShadowVault.exe",
            Path.cwd() / "dist" / "ShadowVault.exe",
            self.project_root / "ShadowVault.exe",
        ]
        for c in candidates:
            if c.exists():
                return c
        return None

    def find_boot_sdi(self) -> Optional[Path]:
        """Locate Windows `boot.sdi` required for WinPE/WinRE RAMDisk booting."""
        candidates = [
            Path(r"C:\Windows\Boot\DVD\EFI\boot.sdi"),
            Path(r"C:\Windows\Boot\DVD\PCAT\boot.sdi"),
            Path(r"C:\Windows\System32\boot.sdi"),
        ]
        for c in candidates:
            if c.exists():
                return c
        return None

    def create_winpe_ramdisk_bcd(self, bcd_path: Path, *, uefi: bool) -> None:
        """Build a hardware-independent WinPE RAMDisk BCD pointing to `[boot]\\sources\\boot.wim`.

        Replaces the host-OS BCD created by `bcdboot` (which causes 0xc000000e on other PCs).
        """
        bcd_path = Path(bcd_path)
        bcd_path.parent.mkdir(parents=True, exist_ok=True)
        if bcd_path.exists():
            try:
                os.chmod(bcd_path, 0o666)
                bcd_path.unlink()
            except OSError:
                pass

        store = str(bcd_path)
        winload = r"\Windows\System32\Boot\winload.efi" if uefi else r"\Windows\System32\Boot\winload.exe"

        def _bcd(args: List[str]) -> str:
            res = self._runner(["bcdedit", "/store", store] + args, timeout=30)
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"bcdedit failed: {args}").strip()
                raise RescueBuildError(f"BCD creation failed ({' '.join(args)}): {err}")
            return (res.stdout or "").strip()

        res_create = self._runner(["bcdedit", "/createstore", store], timeout=30)
        if res_create.returncode != 0:
            err = (res_create.stderr or res_create.stdout or "bcdedit /createstore failed").strip()
            raise RescueBuildError(f"Failed to create BCD store {store}: {err}")

        _bcd(["/create", "{bootmgr}", "/d", "ShadowVault Rescue Boot Manager"])
        _bcd(["/set", "{bootmgr}", "device", "boot"])
        _bcd(["/set", "{bootmgr}", "timeout", "5"])

        _bcd(["/create", "{ramdiskoptions}", "/d", "ShadowVault Ramdisk Options"])
        _bcd(["/set", "{ramdiskoptions}", "ramdisksdidevice", "boot"])
        _bcd(["/set", "{ramdiskoptions}", "ramdisksdipath", r"\Boot\boot.sdi"])

        out = _bcd(["/create", "/d", "ShadowVault Rescue Environment (WinRE)", "/application", "osloader"])
        guid_match = re.search(r"\{[0-9a-fA-F\-]+\}", out)
        if not guid_match:
            raise RescueBuildError(f"Could not parse OS loader GUID from bcdedit output: {out!r}")
        guid = guid_match.group(0)

        _bcd(["/set", guid, "device", r"ramdisk=[boot]\sources\boot.wim,{ramdiskoptions}"])
        _bcd(["/set", guid, "osdevice", r"ramdisk=[boot]\sources\boot.wim,{ramdiskoptions}"])
        _bcd(["/set", guid, "path", winload])
        _bcd(["/set", guid, "systemroot", r"\Windows"])
        _bcd(["/set", guid, "detecthal", "Yes"])
        _bcd(["/set", guid, "winpe", "Yes"])
        _bcd(["/displayorder", guid, "/addlast"])
        _bcd(["/default", guid])

    def find_oscdimg(self) -> Optional[Path]:
        """Locate Windows ADK `oscdimg.exe` for optional bootable ISO generation."""
        candidates = [
            Path(r"C:\Program Files (x86)\Windows Kits\10\Assessment and Deployment Kit\Deployment Tools\amd64\Oscdimg\oscdimg.exe"),
            Path(r"C:\Program Files\Windows Kits\10\Assessment and Deployment Kit\Deployment Tools\amd64\Oscdimg\oscdimg.exe"),
        ]
        for c in candidates:
            if c.exists():
                return c
        found = shutil.which("oscdimg")
        return Path(found) if found else None

    def list_usb_disks(self) -> List[USBDriveInfo]:
        """Return ONLY physical USB-attached disks so internal SSDs can never be wiped."""
        if os.name != "nt" and self._runner == _default_run:
            return []
        ps = (
            "$disks = @(Get-Disk | Where-Object { $_.BusType -eq 'USB' } | ForEach-Object { "
            "  $letters = @(Get-Partition -DiskNumber $_.Number -ErrorAction SilentlyContinue | "
            "    Where-Object { $_.DriveLetter } | ForEach-Object { $_.DriveLetter + ':' }); "
            "  [PSCustomObject]@{ "
            "    DiskNumber = $_.Number; "
            "    FriendlyName = [string]$_.FriendlyName; "
            "    Size = [int64]$_.Size; "
            "    DriveLetters = $letters; "
            "    PartitionStyle = [string]$_.PartitionStyle "
            "  } "
            "}); "
            "if ($disks.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $disks -Depth 3 -Compress }"
        )
        try:
            res = self._runner(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                timeout=20,
            )
            if res.returncode != 0 or not (res.stdout or "").strip():
                return []
            data = json.loads(res.stdout)
        except Exception as exc:
            logger.debug("list_usb_disks unavailable (e.g. WinPE without PowerShell): %s", exc)
            return []
        if isinstance(data, dict):
            data = [data]
        return [
            USBDriveInfo(
                disk_number=int(d["DiskNumber"]),
                friendly_name=str(d.get("FriendlyName", "USB Drive")),
                size_bytes=int(d.get("Size", 0)),
                drive_letters=[str(x) for x in (d.get("DriveLetters") or [])],
                partition_style=str(d.get("PartitionStyle", "")),
            )
            for d in data
            if isinstance(d, dict)
        ]

    def customize_boot_wim(
        self,
        source_wim: str,
        dest_wim: Path,
        *,
        inject_host_drivers: bool = True,
        python_runtime_dir: Optional[Path] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        percent_cb: Optional[Callable[[float, str], None]] = None,
    ) -> Path:
        """Copy, mount, inject ShadowVault + drivers, and commit a custom `boot.wim`."""
        if self._runner == _default_run and not is_admin():
            raise RescueBuildError(
                "Administrator privileges are required to mount and customize boot.wim with DISM."
            )

        def _log(msg: str, pct: Optional[float] = None) -> None:
            logger.info(msg)
            if progress_cb:
                progress_cb(msg)
            if percent_cb and pct is not None:
                percent_cb(pct, msg)

        dest_wim = Path(dest_wim)
        dest_wim.parent.mkdir(parents=True, exist_ok=True)
        _log(f"Copying base boot image from {source_wim}...", 5.0)
        if self._runner == _default_run:
            shutil.copy2(source_wim, dest_wim)
            os.chmod(dest_wim, 0o666)
        else:
            dest_wim.write_bytes(b"MOCK_WIM")

        with tempfile.TemporaryDirectory(prefix="shadowvault_wim_") as tmp:
            tmp_path = Path(tmp)
            mount_dir = tmp_path / "mount"
            drivers_dir = tmp_path / "drivers"
            mount_dir.mkdir(parents=True, exist_ok=True)

            if inject_host_drivers:
                drivers_dir.mkdir(parents=True, exist_ok=True)
                _log("Exporting host Windows storage/NVMe/USB drivers via DISM...", 15.0)
                exp = self._runner(
                    ["dism", "/Online", "/Export-Driver", f"/Destination:{drivers_dir}"],
                    timeout=300,
                )
                if exp.returncode != 0:
                    _log(
                        f"Warning: Host driver export returned code {exp.returncode}; "
                        "continuing with built-in WinRE drivers."
                    )

            _log(f"Mounting {dest_wim.name} via DISM...", 30.0)
            mnt = self._runner(
                [
                    "dism",
                    "/Mount-Wim",
                    f"/WimFile:{dest_wim}",
                    "/Index:1",
                    f"/MountDir:{mount_dir}",
                ],
                timeout=300,
            )
            if mnt.returncode != 0:
                raise RescueBuildError(
                    f"DISM /Mount-Wim failed: {(mnt.stderr or mnt.stdout or '').strip()}"
                )

            committed = False
            try:
                if inject_host_drivers and drivers_dir.exists():
                    _log("Injecting exported storage/NVMe/USB drivers into Rescue image...", 42.0)
                    add_drv = self._runner(
                        [
                            "dism",
                            f"/Image:{mount_dir}",
                            "/Add-Driver",
                            f"/Driver:{drivers_dir}",
                            "/Recurse",
                        ],
                        timeout=600,
                    )
                    if add_drv.returncode != 0:
                        _log(
                            "Warning: Some drivers were skipped by DISM (normal for non-WinPE drivers)."
                        )

                # Increase WinPE RAMDisk scratch space to 256 MB so standalone ShadowVault.exe unpacks cleanly
                _log("Setting WinPE RAMDisk scratch space to 256 MB...", 54.0)
                self._runner(
                    ["dism", f"/Image:{mount_dir}", "/Set-ScratchSpace:256"],
                    timeout=60,
                )

                # Embed Tkinter-free console ShadowVaultRescue.exe first (most reliable in WinRE)
                rescue_exe = self.find_rescue_exe()
                standalone_exe = self.find_standalone_exe()
                sv_root = mount_dir / "ShadowVault"
                sv_root.mkdir(parents=True, exist_ok=True)
                if rescue_exe is not None:
                    _log(f"Embedding Tkinter-free console {rescue_exe.name} into boot.wim...", 58.0)
                    shutil.copy2(rescue_exe, sv_root / "ShadowVaultRescue.exe")
                elif standalone_exe is not None:
                    _log(f"Embedding standalone {standalone_exe.name} into boot.wim...", 58.0)
                    shutil.copy2(standalone_exe, sv_root / "ShadowVault.exe")

                sv_dest = sv_root / "shadowvault"
                sv_src = self.project_root / "shadowvault"
                if sv_src.exists():
                    _log("Embedding ShadowVault rescue modules into boot.wim...", 60.0)
                    shutil.copytree(
                        sv_src,
                        sv_dest,
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                    )

                if python_runtime_dir and Path(python_runtime_dir).exists():
                    _log(f"Bundling portable Python runtime from {python_runtime_dir}...", 63.0)
                    shutil.copytree(
                        Path(python_runtime_dir),
                        sv_root / "python",
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "test", "tests"),
                    )

                sys32 = mount_dir / "Windows" / "System32"
                sys32.mkdir(parents=True, exist_ok=True)
                (sys32 / "winpeshl.ini").write_text(generate_winpeshl_ini(), encoding="utf-8")
                (sys32 / "startnet.cmd").write_text(generate_startnet_cmd(), encoding="utf-8")

                _log("Committing and unmounting boot.wim (this may take 1-2 minutes)...", 68.0)
                unmnt = self._runner(
                    ["dism", "/Unmount-Wim", f"/MountDir:{mount_dir}", "/Commit"],
                    timeout=300,
                )
                if unmnt.returncode != 0:
                    raise RescueBuildError(
                        f"DISM /Unmount-Wim /Commit failed: {(unmnt.stderr or unmnt.stdout or '').strip()}"
                    )
                committed = True
            finally:
                if not committed:
                    _log("Error occurred; discarding mounted WIM cleanly...")
                    self._runner(
                        ["dism", "/Unmount-Wim", f"/MountDir:{mount_dir}", "/Discard"],
                        timeout=180,
                    )

        return dest_wim

    def build_rescue_wim_for_ventoy(
        self,
        output_wim: Path,
        *,
        source_wim: Optional[str] = None,
        inject_host_drivers: bool = True,
        python_runtime_dir: Optional[Path] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        percent_cb: Optional[Callable[[float, str], None]] = None,
    ) -> Path:
        """Build a standalone bootable `ShadowVault_Rescue.wim` ready to copy onto a Ventoy USB."""
        if self._runner == _default_run and not is_admin():
            raise RescueBuildError(
                "Administrator privileges are required to build ShadowVault_Rescue.wim with DISM."
            )

        if not source_wim:
            sources = self.find_boot_image_sources()
            if not sources:
                raise RescueBuildError(
                    "No WinRE (winre.wim) or Windows ADK (winpe.wim) image found on this PC."
                )
            source_wim = sources[0].path

        out_path = Path(output_wim)
        self.customize_boot_wim(
            source_wim,
            out_path,
            inject_host_drivers=inject_host_drivers,
            python_runtime_dir=python_runtime_dir,
            progress_cb=progress_cb,
            percent_cb=lambda pct, msg: percent_cb(min(98.0, pct * 1.35), msg) if percent_cb else None,
        )
        final_msg = (
            f"Ventoy Rescue WIM ready: {out_path}\n"
            "Copy this .wim file onto your Ventoy USB drive (with ventoy_wimboot.img in \\ventoy\\) and boot!"
        )
        if progress_cb:
            progress_cb(final_msg)
        if percent_cb:
            percent_cb(100.0, f"Ventoy Rescue WIM ready: {out_path.name}")
        return out_path

    def build_rescue_usb(
        self,
        usb_disk: USBDriveInfo,
        *,
        source_wim: Optional[str] = None,
        inject_host_drivers: bool = True,
        python_runtime_dir: Optional[Path] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        percent_cb: Optional[Callable[[float, str], None]] = None,
    ) -> str:
        """Format a USB drive and write a bootable UEFI/BIOS ShadowVault Rescue environment."""
        if self._runner == _default_run and not is_admin():
            raise RescueBuildError(
                "Administrator privileges are required to build a bootable Rescue USB."
            )

        def _log(msg: str, pct: Optional[float] = None) -> None:
            logger.info(msg)
            if progress_cb:
                progress_cb(msg)
            if percent_cb and pct is not None:
                percent_cb(pct, msg)

        if self._runner == _default_run:
            usb_disks = self.list_usb_disks()
            if not any(d.disk_number == usb_disk.disk_number for d in usb_disks):
                raise RescueBuildError(
                    f"Disk {usb_disk.disk_number} is not listed as a removable USB disk. Aborting for safety."
                )

        if not source_wim:
            sources = self.find_boot_image_sources()
            if not sources:
                raise RescueBuildError(
                    "No WinRE (winre.wim) or Windows ADK (winpe.wim) image found on this PC."
                )
            source_wim = sources[0].path

        boot_letter = self._pick_free_drive_letter(["S", "R", "Q", "V"])
        data_letter = self._pick_free_drive_letter(["T", "U", "W", "Y"], exclude={boot_letter})

        with tempfile.TemporaryDirectory(prefix="shadowvault_usb_") as tmp:
            tmp_path = Path(tmp)
            staged_wim = self.customize_boot_wim(
                source_wim,
                tmp_path / "boot.wim",
                inject_host_drivers=inject_host_drivers,
                python_runtime_dir=python_runtime_dir,
                progress_cb=progress_cb,
                percent_cb=percent_cb,
            )

            dp_script = tmp_path / "format_usb.txt"
            dp_script.write_text(
                build_usb_diskpart_script(
                    usb_disk.disk_number,
                    usb_disk.size_bytes,
                    boot_letter=boot_letter,
                    data_letter=data_letter,
                ),
                encoding="utf-8",
            )
            _log(f"Partitioning and formatting USB Disk {usb_disk.disk_number} via DiskPart...", 78.0)
            dp = self._runner(["diskpart", "/s", str(dp_script)], timeout=180)
            if dp.returncode != 0:
                raise RescueBuildError(
                    f"DiskPart failed: {(dp.stderr or dp.stdout or '').strip()}"
                )

            boot_root = Path(f"{boot_letter}:\\")
            _log(f"Writing UEFI & BIOS boot files to {boot_letter}:\\ ...", 84.0)
            bcd = self._runner(
                ["bcdboot", r"C:\Windows", "/s", f"{boot_letter}:", "/f", "ALL"],
                timeout=60,
            )
            if bcd.returncode != 0:
                _log(f"Warning: bcdboot returned {bcd.returncode}: {(bcd.stderr or bcd.stdout or '').strip()}")

            boot_sdi = self.find_boot_sdi()
            if self._runner == _default_run:
                if not boot_sdi:
                    raise RescueBuildError(
                        "Could not find Windows boot.sdi in C:\\Windows\\Boot\\DVD\\EFI\\boot.sdi."
                    )
                (boot_root / "Boot").mkdir(parents=True, exist_ok=True)
                shutil.copy2(boot_sdi, boot_root / "Boot" / "boot.sdi")
                (boot_root / "sources").mkdir(parents=True, exist_ok=True)
                _log(f"Copying customized Rescue boot.wim to {boot_letter}:\\sources\\boot.wim ...", 88.0)
                shutil.copy2(staged_wim, boot_root / "sources" / "boot.wim")

            _log("Building hardware-independent UEFI & BIOS WinPE RAMDisk BCD stores...", 95.0)
            self.create_winpe_ramdisk_bcd(boot_root / "EFI" / "Microsoft" / "Boot" / "BCD", uefi=True)
            self.create_winpe_ramdisk_bcd(boot_root / "Boot" / "BCD", uefi=False)

            self._runner(["bootsect", "/nt60", f"{boot_letter}:", "/force", "/mbr"], timeout=60)
            _log(f"Rescue USB created successfully on Disk {usb_disk.disk_number} ({boot_letter}:).", 100.0)
            return f"Bootable ShadowVault Rescue USB ready on Disk {usb_disk.disk_number} ({boot_letter}:)."

    @staticmethod
    def _pick_free_drive_letter(preferred: List[str], exclude: Optional[set] = None) -> str:
        exclude = exclude or set()
        for letter in preferred:
            if letter in exclude:
                continue
            if not Path(f"{letter}:\\").exists():
                return letter
        return preferred[0]

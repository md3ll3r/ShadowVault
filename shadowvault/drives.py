"""Windows drive and volume discovery using Win32 APIs and PowerShell CIM."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


DRIVE_TYPE_MAP = {
    0: "Unknown",
    1: "No Root",
    2: "Removable",
    3: "Fixed",
    4: "Network",
    5: "CD-ROM",
    6: "RAM Disk",
}


@dataclass
class DriveInfo:
    letter: str  # e.g. "C:"
    root_path: str  # e.g. "C:\\"
    label: str
    filesystem: str
    drive_type: str
    total_bytes: int
    free_bytes: int
    is_system: bool
    vss_supported: bool
    device_id: str = ""  # e.g. "\\?\Volume{...}\"
    bitlocker_status: str = "Unknown"  # On (Unlocked) | Locked | Suspended | Off | Unknown
    bitlocker_locked: bool = False

    @property
    def used_bytes(self) -> int:
        return max(0, self.total_bytes - self.free_bytes)

    @property
    def used_percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return (self.used_bytes / self.total_bytes) * 100.0

    @property
    def display_name(self) -> str:
        lbl = self.label or "Local Disk"
        tag = " [OS]" if self.is_system else ""
        return f"{self.letter} ({lbl}){tag}"


def normalize_drive_letter(drive: str) -> str:
    """Normalize 'c', 'C:', 'C:\\' -> 'C:'."""
    cleaned = drive.strip().upper().rstrip("\\/")
    if len(cleaned) == 1 and cleaned.isalpha():
        return f"{cleaned}:"
    if len(cleaned) == 2 and cleaned[0].isalpha() and cleaned[1] == ":":
        return cleaned
    raise ValueError(f"Invalid Windows drive letter: {drive!r}")


def get_system_drive() -> str:
    """Return the active Windows OS drive letter, e.g. 'C:'."""
    sys_drive = os.environ.get("SystemDrive", "C:")
    try:
        return normalize_drive_letter(sys_drive)
    except ValueError:
        return "C:"


def _query_volume_guids() -> dict[str, str]:
    """Map drive letter (e.g. 'C:') to Windows Volume GUID path via CIM."""
    if os.name != "nt":
        return {}
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-CimInstance Win32_Volume | Where-Object { $_.DriveLetter } | "
        "Select-Object DriveLetter, DeviceID | ConvertTo-Json -Compress",
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        data = json.loads(res.stdout)
        if isinstance(data, dict):
            data = [data]
        mapping: dict[str, str] = {}
        for item in data:
            dl = str(item.get("DriveLetter", "")).upper().strip()
            dev = str(item.get("DeviceID", "")).strip()
            if dl and dev:
                mapping[dl] = dev
        return mapping
    except Exception:
        return {}


def list_drives(include_optical: bool = False) -> List[DriveInfo]:
    """Enumerate mounted Windows logical drives using Win32 Kernel32 APIs."""
    if os.name != "nt":
        return []

    kernel32 = ctypes.windll.kernel32
    bitmask = kernel32.GetLogicalDrives()
    system_drive = get_system_drive()
    volume_guids = _query_volume_guids()

    # Best-effort BitLocker status lookup (single manage-bde call)
    from .bitlocker import BitLockerManager

    bl_map = BitLockerManager().list_all_statuses()
    drives: List[DriveInfo] = []

    for i in range(26):
        if not (bitmask & (1 << i)):
            continue
        letter = f"{chr(65 + i)}:"
        root = f"{letter}\\"

        dtype_code = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        dtype_str = DRIVE_TYPE_MAP.get(dtype_code, "Unknown")
        if not include_optical and dtype_code in (5, 1):
            continue

        # Query volume label & filesystem
        vol_name_buf = ctypes.create_unicode_buffer(261)
        fs_name_buf = ctypes.create_unicode_buffer(261)
        ok_vol = kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root),
            vol_name_buf,
            len(vol_name_buf),
            None,
            None,
            None,
            fs_name_buf,
            len(fs_name_buf),
        )
        label = vol_name_buf.value if ok_vol else ""
        filesystem = fs_name_buf.value.upper() if ok_vol else "RAW"

        # Query capacity & free space
        free_avail = ctypes.c_ulonglong(0)
        total_bytes = ctypes.c_ulonglong(0)
        total_free = ctypes.c_ulonglong(0)
        ok_space = kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(root),
            ctypes.byref(free_avail),
            ctypes.byref(total_bytes),
            ctypes.byref(total_free),
        )
        total = int(total_bytes.value) if ok_space else 0
        free = int(free_avail.value) if ok_space else 0

        # VSS natively supports NTFS and ReFS on fixed local drives
        vss_ok = (dtype_code == 3) and (filesystem in ("NTFS", "REFS"))

        bl_info = bl_map.get(letter)
        bl_badge = bl_info.badge if bl_info else "Unknown"
        bl_locked = bl_info.is_locked if bl_info else False

        drives.append(
            DriveInfo(
                letter=letter,
                root_path=root,
                label=label,
                filesystem=filesystem,
                drive_type=dtype_str,
                total_bytes=total,
                free_bytes=free,
                is_system=(letter == system_drive),
                vss_supported=vss_ok,
                device_id=volume_guids.get(letter, ""),
                bitlocker_status=bl_badge,
                bitlocker_locked=bl_locked,
            )
        )

    return drives


def get_drive_info(drive: str) -> Optional[DriveInfo]:
    """Return DriveInfo for a specific drive letter, or None if not found."""
    target = normalize_drive_letter(drive)
    for info in list_drives(include_optical=True):
        if info.letter == target:
            return info
    return None


def validate_backup_paths(source_drive: str, dest_dir: Path) -> List[str]:
    """Return a list of warnings/errors for a backup source -> destination pair.

    Raises ValueError on hard blockers (e.g. invalid source or same drive).
    """
    src = normalize_drive_letter(source_drive)
    resolved_dest = dest_dir.resolve()
    dest_drive = resolved_dest.drive.upper()

    warnings: List[str] = []
    if dest_drive == src:
        raise ValueError(
            f"Destination ({resolved_dest}) is on the same drive as source ({src}). "
            "Hot imaging must write to a different drive to avoid recursive I/O and space exhaustion."
        )

    src_info = get_drive_info(src)
    if src_info is None:
        raise ValueError(f"Source drive {src} was not found.")
    if not src_info.vss_supported:
        warnings.append(
            f"Drive {src} ({src_info.filesystem}, {src_info.drive_type}) may not support VSS snapshots."
        )

    if dest_drive:
        dest_info = get_drive_info(dest_drive)
        if dest_info and dest_info.bitlocker_locked:
            raise ValueError(
                f"Destination drive {dest_drive} is BitLocker-locked. "
                "Unlock it first using ShadowVault's BitLocker unlock tool."
            )
        if dest_info and dest_info.free_bytes < src_info.used_bytes:
            warnings.append(
                f"Destination {dest_drive} has {dest_info.free_bytes:,} bytes free, "
                f"which is less than source used space ({src_info.used_bytes:,} bytes). "
                "Compression may help, but backup could run out of space."
            )
        if src_info.bitlocker_status.startswith("On") and dest_info and dest_info.bitlocker_status == "Off":
            warnings.append(
                f"Source {src} is BitLocker-encrypted, while destination {dest_drive} is not. "
                "VSS hot images are captured decrypted; consider storing backups on a BitLocker-encrypted drive."
            )
    return warnings

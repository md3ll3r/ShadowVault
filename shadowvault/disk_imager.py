"""Whole-disk multi-partition imaging (.svdisk) and bare-metal blank-disk restore."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

from .bitmap import apply_volatile_exclusions, query_volume_bitmap
from .config import DEFAULT_CHUNK_SIZE, HistoryEntry, HistoryStore, is_admin
from .drives import get_system_drive, normalize_drive_letter
from .imager import (
    DEFAULT_COMPRESSION,
    ImageManifest,
    ImageProgress,
    Win32RawReader,
    verify_image,
    write_image_from_stream,
)
from .restore import RestoreError, restore_to_volume
from .vss import VSSManager
from .winpe import is_winpe, repair_bootloader

logger = logging.getLogger("shadowvault.disk_imager")

# Well-known GPT Partition Type GUIDs
GPT_TYPE_EFI = "{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}"
GPT_TYPE_MSR = "{e3c9e316-0b5c-4db8-817d-f92df00215ae}"
GPT_TYPE_BASIC_DATA = "{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}"
GPT_TYPE_RECOVERY = "{de94bba4-06d1-4d40-a16a-bfd50179d6ac}"


class DiskImageError(RuntimeError):
    """Raised when whole-disk imaging or bare-metal restore fails."""


@dataclass
class PartitionInfo:
    disk_number: int
    partition_number: int
    drive_letter: str  # "" or "C:"
    part_type: str  # "System", "Reserved", "Basic", "Recovery", etc.
    gpt_type: str
    offset_bytes: int
    size_bytes: int
    is_boot: bool = False
    is_system: bool = False
    is_active: bool = False

    @property
    def device_path(self) -> str:
        return rf"\\?\GLOBALROOT\Device\Harddisk{self.disk_number}\Partition{self.partition_number}"

    @property
    def is_msr(self) -> bool:
        return (
            self.part_type.lower() == "reserved"
            or self.gpt_type.lower() == GPT_TYPE_MSR
        )

    @property
    def is_efi(self) -> bool:
        return (
            self.part_type.lower() == "system"
            or self.gpt_type.lower() == GPT_TYPE_EFI
        )

    @property
    def is_recovery(self) -> bool:
        return (
            self.part_type.lower() == "recovery"
            or self.gpt_type.lower() == GPT_TYPE_RECOVERY
        )


@dataclass
class PhysicalDiskInfo:
    disk_number: int
    friendly_name: str
    bus_type: str
    partition_style: str  # "GPT" | "MBR" | "RAW"
    size_bytes: int
    is_boot_disk: bool = False
    partitions: List[PartitionInfo] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        gb = self.size_bytes / (1024 ** 3)
        tag = " [OS DISK]" if self.is_boot_disk else ""
        return (
            f"Disk {self.disk_number}: {self.friendly_name} "
            f"({gb:.1f} GiB, {self.partition_style}, {len(self.partitions)} parts){tag}"
        )


@dataclass
class DiskPartitionImageEntry:
    partition_number: int
    drive_letter: str
    part_type: str
    gpt_type: str
    offset_bytes: int
    size_bytes: int
    imaged: bool
    image_file: str = ""  # relative filename inside .svdisk folder
    method: str = ""  # "vss" | "raw" | "metadata_only"
    sha256: str = ""


@dataclass
class DiskBundleManifest:
    format_version: str
    bundle_name: str
    created_at: str
    hostname: str
    disk_number: int
    friendly_name: str
    partition_style: str
    disk_size_bytes: int
    compression: str
    partitions: List[DiskPartitionImageEntry] = field(default_factory=list)
    duration_seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_bundle(cls, bundle_dir: Path) -> "DiskBundleManifest":
        mpath = Path(bundle_dir) / "disk_manifest.json"
        if not mpath.exists():
            raise DiskImageError(f"disk_manifest.json not found in {bundle_dir}")
        data = json.loads(mpath.read_text(encoding="utf-8"))
        parts = [DiskPartitionImageEntry(**p) for p in data.pop("partitions", [])]
        return cls(partitions=parts, **data)


def _default_run(cmd: List[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def list_physical_disks(runner=None) -> List[PhysicalDiskInfo]:
    """Enumerate all physical disks and their partitions via PowerShell Storage module."""
    if os.name != "nt" and runner is None:
        return []
    run_fn = runner or _default_run
    sys_letter = get_system_drive()[0]
    ps = (
        "$disks = @(Get-Disk | Sort-Object Number | ForEach-Object { "
        "  $d = $_; "
        "  $parts = @(Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | "
        "    Sort-Object PartitionNumber | ForEach-Object { "
        "      $dl = if ($_.DriveLetter) { ($_.DriveLetter.ToString().ToUpper() + ':') } else { '' }; "
        "      [PSCustomObject]@{ "
        "        DiskNumber = $d.Number; "
        "        PartitionNumber = $_.PartitionNumber; "
        "        DriveLetter = $dl; "
        "        Type = [string]$_.Type; "
        "        GptType = [string]$_.GptType; "
        "        Offset = [int64]$_.Offset; "
        "        Size = [int64]$_.Size; "
        "        IsBoot = [bool]$_.IsBoot; "
        "        IsSystem = [bool]$_.IsSystem; "
        "        IsActive = [bool]$_.IsActive "
        "      } "
        "    }); "
        "  [PSCustomObject]@{ "
        "    DiskNumber = $d.Number; "
        "    FriendlyName = [string]$d.FriendlyName; "
        "    BusType = [string]$d.BusType; "
        "    PartitionStyle = [string]$d.PartitionStyle; "
        "    Size = [int64]$d.Size; "
        "    IsBoot = [bool]$d.IsBoot; "
        "    Partitions = $parts "
        "  } "
        "}); "
        "if ($disks.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $disks -Depth 4 -Compress }"
    )
    try:
        res = run_fn(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=25)
        if res.returncode == 0 and (res.stdout or "").strip():
            data = json.loads(res.stdout)
        else:
            return _list_physical_disks_diskpart(run_fn)
    except Exception as exc:
        logger.debug("PowerShell Get-Disk unavailable (%s); falling back to DiskPart", exc)
        return _list_physical_disks_diskpart(run_fn)
    if isinstance(data, dict):
        data = [data]

    disks: List[PhysicalDiskInfo] = []
    for d in data:
        if not isinstance(d, dict):
            continue
        parts = [
            PartitionInfo(
                disk_number=int(p["DiskNumber"]),
                partition_number=int(p["PartitionNumber"]),
                drive_letter=str(p.get("DriveLetter", "")),
                part_type=str(p.get("Type", "")),
                gpt_type=str(p.get("GptType", "")),
                offset_bytes=int(p.get("Offset", 0)),
                size_bytes=int(p.get("Size", 0)),
                is_boot=bool(p.get("IsBoot", False)),
                is_system=bool(p.get("IsSystem", False)),
                is_active=bool(p.get("IsActive", False)),
            )
            for p in (d.get("Partitions") or [])
            if isinstance(p, dict)
        ]
        is_os = bool(d.get("IsBoot", False)) or any(
            p.drive_letter == f"{sys_letter}:" for p in parts
        )
        disks.append(
            PhysicalDiskInfo(
                disk_number=int(d["DiskNumber"]),
                friendly_name=str(d.get("FriendlyName", "Disk")),
                bus_type=str(d.get("BusType", "")),
                partition_style=str(d.get("PartitionStyle", "RAW")),
                size_bytes=int(d.get("Size", 0)),
                is_boot_disk=is_os,
                partitions=parts,
            )
        )
    return disks


def _list_physical_disks_diskpart(run_fn) -> List[PhysicalDiskInfo]:
    """WinPE-safe fallback: enumerate physical disks via `diskpart` when PowerShell is absent."""
    import re

    script_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
            tf.write("list disk\nexit\n")
            script_path = Path(tf.name)
        res = run_fn(["diskpart", "/s", str(script_path)], timeout=30)
        if res.returncode != 0 or not (res.stdout or "").strip():
            return []
        disks: List[PhysicalDiskInfo] = []
        for line in res.stdout.splitlines():
            # e.g. "  Disk 0    Online          238 GB      0 B        *"
            m = re.match(
                r"^\s*Disk\s+(\d+)\s+(\S+)\s+(\d+)\s+(B|KB|MB|GB|TB)\s+.*?(\*)?\s*$",
                line,
                re.IGNORECASE,
            )
            if not m:
                continue
            num = int(m.group(1))
            val = int(m.group(3))
            unit = m.group(4).upper()
            mult = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}[unit]
            is_gpt = bool(m.group(5))
            disks.append(
                PhysicalDiskInfo(
                    disk_number=num,
                    friendly_name=f"Physical Disk {num} ({m.group(2)})",
                    bus_type="Unknown",
                    partition_style="GPT" if is_gpt else "MBR",
                    size_bytes=val * mult,
                    is_boot_disk=False,
                    partitions=[],
                )
            )
        return disks
    except Exception:
        return []
    finally:
        if script_path is not None:
            script_path.unlink(missing_ok=True)


def build_blank_gpt_diskpart_script(
    disk_number: int,
    *,
    efi_letter: str = "S",
    os_letter: str = "W",
    os_size_mb: Optional[int] = None,
    include_recovery_mb: int = 0,
) -> str:
    """Generate a clean UEFI GPT DiskPart script for a blank replacement SSD.

    Layout:
      1. 260 MB FAT32 EFI System Partition (assigned `efi_letter`)
      2. 16 MB Microsoft Reserved (MSR)
      3. Primary Windows NTFS partition (assigned `os_letter`)
      4. Optional WinRE Recovery partition (if `include_recovery_mb > 0`)
    """
    if disk_number < 0:
        raise DiskImageError(f"Invalid target disk number: {disk_number}")
    efi_l = efi_letter.strip().upper()[0]
    os_l = os_letter.strip().upper()[0]

    lines = [
        f"select disk {disk_number}",
        "clean",
        "convert gpt",
        "create partition efi size=260",
        'format quick fs=fat32 label="System"',
        f"assign letter={efi_l}",
        "create partition msr size=16",
    ]
    if os_size_mb and os_size_mb > 0:
        lines.append(f"create partition primary size={int(os_size_mb)}")
    else:
        lines.append("create partition primary")
    lines += [
        'format quick fs=ntfs label="Windows"',
        f"assign letter={os_l}",
    ]
    if include_recovery_mb > 0:
        lines += [
            f"create partition primary size={int(include_recovery_mb)}",
            'format quick fs=ntfs label="Recovery"',
            f'set id="{GPT_TYPE_RECOVERY.strip("{}")}"',
            "gpt attributes=0x8000000000000001",
        ]
    lines.append("exit")
    return "\n".join(lines) + "\n"


def build_bundle_diskpart_script(
    disk_number: int,
    bundle: DiskBundleManifest,
    assigned_letters: dict[int, str],
) -> str:
    """Generate a DiskPart script recreating every partition from a `.svdisk` bundle."""
    if disk_number < 0:
        raise DiskImageError(f"Invalid target disk number: {disk_number}")
    style = "gpt" if bundle.partition_style.upper() != "MBR" else "mbr"

    lines = [
        f"select disk {disk_number}",
        "clean",
        f"convert {style}",
    ]

    for idx, part in enumerate(bundle.partitions):
        size_mb = max(1, int(round(part.size_bytes / (1024 * 1024))))
        is_last = idx == len(bundle.partitions) - 1
        letter = assigned_letters.get(part.partition_number)

        ptype = part.part_type.lower()
        gpt = part.gpt_type.lower()

        if style == "gpt" and (ptype == "reserved" or gpt == GPT_TYPE_MSR):
            lines.append(f"create partition msr size={max(16, size_mb)}")
            continue

        if style == "gpt" and (ptype == "system" or gpt == GPT_TYPE_EFI):
            lines.append(f"create partition efi size={max(100, size_mb)}")
            lines.append('format quick fs=fat32 label="System"')
            if letter:
                lines.append(f"assign letter={letter}")
            continue

        if is_last and not (ptype == "recovery" or gpt == GPT_TYPE_RECOVERY):
            lines.append("create partition primary")
        else:
            lines.append(f"create partition primary size={size_mb}")

        if ptype == "recovery" or gpt == GPT_TYPE_RECOVERY:
            lines.append('format quick fs=ntfs label="Recovery"')
            if letter:
                lines.append(f"assign letter={letter}")
            if style == "gpt":
                lines.append(f'set id="{GPT_TYPE_RECOVERY.strip("{}")}"')
                lines.append("gpt attributes=0x8000000000000001")
        else:
            lines.append("format quick fs=ntfs")
            if letter:
                lines.append(f"assign letter={letter}")

    lines.append("exit")
    return "\n".join(lines) + "\n"


def create_whole_disk_image(
    disk_number: int,
    dest_dir: Path,
    *,
    compression: str = DEFAULT_COMPRESSION,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    verify_after: bool = False,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    vss_manager: Optional[VSSManager] = None,
    history_store: Optional[HistoryStore] = None,
    runner=None,
) -> DiskBundleManifest:
    """Image ALL partitions on a physical disk into a `.svdisk` bundle directory."""
    if runner is None and not is_admin():
        raise DiskImageError("Administrator privileges are required for whole-disk imaging.")

    disks = list_physical_disks(runner=runner)
    disk = next((d for d in disks if d.disk_number == disk_number), None)
    if disk is None:
        raise DiskImageError(f"Physical Disk {disk_number} was not found.")

    dest_dir = Path(dest_dir).resolve()
    dest_drive = dest_dir.drive.upper()
    if any(p.drive_letter == dest_drive for p in disk.partitions):
        raise DiskImageError(
            f"Destination ({dest_dir}) is on Disk {disk_number} itself. "
            "Whole-disk imaging must write to a different physical drive."
        )

    safe_model = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in disk.friendly_name).strip("_")[:24] or "Disk"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bundle_name = f"Disk{disk_number}_{safe_model}_{stamp}.svdisk"
    bundle_dir = dest_dir / bundle_name
    bundle_dir.mkdir(parents=True, exist_ok=True)

    vss = vss_manager or VSSManager()
    history = history_store or HistoryStore()
    start_time = time.monotonic()
    entries: List[DiskPartitionImageEntry] = []

    def _log(msg: str) -> None:
        logger.info(msg)
        if log_cb:
            log_cb(msg)

    try:
        for part in disk.partitions:
            if part.is_msr:
                _log(f"Partition {part.partition_number} (MSR {part.size_bytes // (1024*1024)} MiB): recorded metadata only.")
                entries.append(
                    DiskPartitionImageEntry(
                        partition_number=part.partition_number,
                        drive_letter=part.drive_letter,
                        part_type=part.part_type,
                        gpt_type=part.gpt_type,
                        offset_bytes=part.offset_bytes,
                        size_bytes=part.size_bytes,
                        imaged=False,
                        method="metadata_only",
                    )
                )
                continue

            suffix = part.drive_letter[0] if part.drive_letter else (part.part_type or "Part")
            img_name = f"part{part.partition_number}_{suffix}.svimg"
            img_path = bundle_dir / img_name

            if part.drive_letter:
                _log(f"Partition {part.partition_number} ({part.drive_letter}): creating live VSS snapshot...")
                with vss.snapshot_context(part.drive_letter) as shadow:
                    with Win32RawReader(shadow.device_object, fallback_size=part.size_bytes) as reader:
                        bmap = query_volume_bitmap(reader.handle, f"{part.drive_letter}\\") if reader.handle else None
                        if bmap is not None:
                            apply_volatile_exclusions(
                                bmap,
                                f"{part.drive_letter}\\",
                                exclude_pagefile_hiberfil=True,
                                exclude_temp_files=False,
                            )
                        manifest = write_image_from_stream(
                            reader,
                            reader.total_size,
                            img_path,
                            source_drive=part.drive_letter,
                            source_label=part.part_type,
                            vss_shadow_id=shadow.shadow_id,
                            vss_device_object=shadow.device_object,
                            compression=compression,
                            chunk_size=chunk_size,
                            volume_bitmap=bmap,
                            cancel_event=cancel_event,
                            progress_cb=progress_cb,
                        )
                method = "vss"
            else:
                _log(f"Partition {part.partition_number} ({part.part_type}, unmounted): reading raw partition...")
                with Win32RawReader(part.device_path, fallback_size=part.size_bytes) as reader:
                    manifest = write_image_from_stream(
                        reader,
                        reader.total_size,
                        img_path,
                        source_drive=f"Disk{disk_number}Part{part.partition_number}",
                        source_label=part.part_type,
                        compression=compression,
                        chunk_size=chunk_size,
                        cancel_event=cancel_event,
                        progress_cb=progress_cb,
                    )
                method = "raw"

            if verify_after:
                verify_image(img_path, cancel_event=cancel_event, progress_cb=progress_cb)

            entries.append(
                DiskPartitionImageEntry(
                    partition_number=part.partition_number,
                    drive_letter=part.drive_letter,
                    part_type=part.part_type,
                    gpt_type=part.gpt_type,
                    offset_bytes=part.offset_bytes,
                    size_bytes=part.size_bytes,
                    imaged=True,
                    image_file=img_name,
                    method=method,
                    sha256=manifest.sha256,
                )
            )

        duration = round(max(0.001, time.monotonic() - start_time), 2)
        bundle = DiskBundleManifest(
            format_version="1.0",
            bundle_name=bundle_name,
            created_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            hostname=socket.gethostname(),
            disk_number=disk.disk_number,
            friendly_name=disk.friendly_name,
            partition_style=disk.partition_style,
            disk_size_bytes=disk.size_bytes,
            compression=compression,
            partitions=entries,
            duration_seconds=duration,
        )
        (bundle_dir / "disk_manifest.json").write_text(
            json.dumps(bundle.to_dict(), indent=2), encoding="utf-8"
        )

        total_raw = sum(p.size_bytes for p in entries if p.imaged)
        total_stored = sum(
            (bundle_dir / p.image_file).stat().st_size
            for p in entries
            if p.imaged and (bundle_dir / p.image_file).exists()
        )
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="backup-disk",
                status="success",
                source=f"Disk {disk_number} ({len(entries)} partitions)",
                destination=str(bundle_dir),
                raw_bytes=total_raw,
                stored_bytes=total_stored,
                duration_seconds=duration,
                message=f"Whole-disk image complete ({sum(1 for e in entries if e.imaged)} partitions imaged).",
            )
        )
        return bundle
    except Exception as exc:
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="backup-disk",
                status="failed",
                source=f"Disk {disk_number}",
                destination=str(bundle_dir),
                duration_seconds=round(time.monotonic() - start_time, 2),
                message=str(exc),
            )
        )
        raise


def verify_disk_bundle(
    bundle_dir: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
) -> tuple[bool, str, DiskBundleManifest]:
    """Verify every partition `.svimg` inside a `.svdisk` whole-disk bundle."""
    bundle_dir = Path(bundle_dir)
    bundle = DiskBundleManifest.from_bundle(bundle_dir)
    verified_count = 0
    for part in bundle.partitions:
        if not part.imaged:
            continue
        img_path = bundle_dir / part.image_file
        ok, _, manifest = verify_image(
            img_path, cancel_event=cancel_event, progress_cb=progress_cb
        )
        if not ok or (manifest and part.sha256 and manifest.sha256 != part.sha256):
            raise DiskImageError(
                f"Partition {part.partition_number} ({part.image_file}) failed integrity verification."
            )
        verified_count += 1
    return True, f"Verified {verified_count} partition image(s) in {bundle.bundle_name}.", bundle


def bare_metal_restore(
    source_path: Path,
    target_disk_number: int,
    *,
    dry_run: bool = False,
    repair_boot: bool = True,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    runner=None,
    writer_factory=None,
    history_store: Optional[HistoryStore] = None,
) -> str:
    """Restore a single `.svimg` OR whole-disk `.svdisk` bundle onto a blank physical disk."""
    source_path = Path(source_path)
    run_fn = runner or _default_run

    def _log(msg: str) -> None:
        logger.info(msg)
        if log_cb:
            log_cb(msg)

    if runner is None and not dry_run and not is_admin():
        raise DiskImageError("Administrator privileges are required for bare-metal disk restore.")

    # Safety check: never wipe the active running OS disk
    disks = list_physical_disks(runner=runner)
    target_disk = next((d for d in disks if d.disk_number == target_disk_number), None)
    if target_disk is not None and target_disk.is_boot_disk and not is_winpe() and not dry_run:
        raise DiskImageError(
            f"Refusing to wipe active OS Disk {target_disk_number} while Windows is running from it. "
            "Boot from your ShadowVault Rescue USB (WinPE) to bare-metal restore Disk 0."
        )

    is_bundle = source_path.is_dir() or source_path.name.endswith("disk_manifest.json")
    if is_bundle:
        bundle_dir = source_path.parent if source_path.is_file() else source_path
        _, msg, bundle = verify_disk_bundle(
            bundle_dir, cancel_event=cancel_event, progress_cb=progress_cb
        )
        _log(msg)

        free_letters = _pick_free_letters(len(bundle.partitions) + 2)
        assigned: dict[int, str] = {}
        efi_letter: Optional[str] = None
        os_letter: Optional[str] = None

        for i, part in enumerate(bundle.partitions):
            if part.part_type.lower() == "reserved" or part.gpt_type.lower() == GPT_TYPE_MSR:
                continue
            ltr = free_letters[i]
            assigned[part.partition_number] = ltr
            if part.part_type.lower() == "system" or part.gpt_type.lower() == GPT_TYPE_EFI:
                efi_letter = f"{ltr}:"
            elif part.drive_letter.upper() == "C:" or os_letter is None:
                os_letter = f"{ltr}:"

        dp_script = build_bundle_diskpart_script(target_disk_number, bundle, assigned)
        if dry_run:
            _log("[DRY-RUN] Verified all bundle partitions. DiskPart script preview:\n" + dp_script)
            return f"Dry-run bare-metal restore verified ({len(bundle.partitions)} partitions)."

        _run_diskpart(dp_script, run_fn, _log)
        for part in bundle.partitions:
            if not part.imaged:
                continue
            ltr = assigned.get(part.partition_number)
            if not ltr:
                continue
            _log(f"Restoring partition {part.partition_number} ({part.image_file}) -> {ltr}: ...")
            restore_to_volume(
                bundle_dir / part.image_file,
                f"{ltr}:",
                verify_first=False,  # already verified above
                repair_boot=False,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                writer_factory=writer_factory,
                history_store=history_store,
            )

        if repair_boot and os_letter:
            _log(f"Repairing UEFI/BIOS bootloader on {os_letter} (EFI={efi_letter or 'auto'})...")
            repair_bootloader(
                os_letter,
                efi_drive=efi_letter,
                firmware="UEFI" if bundle.partition_style.upper() == "GPT" else "ALL",
                runner=None if runner is None else run_fn,
            )
        return f"Bare-metal whole-disk restore complete on Disk {target_disk_number}."

    # Single-volume .svimg -> auto-provision GPT (EFI + MSR + Primary) and restore
    _, msg, manifest = verify_image(source_path, cancel_event=cancel_event, progress_cb=progress_cb)
    _log(msg)
    letters = _pick_free_letters(2)
    efi_l, os_l = letters[0], letters[1]
    dp_script = build_blank_gpt_diskpart_script(
        target_disk_number, efi_letter=efi_l, os_letter=os_l
    )
    if dry_run:
        _log("[DRY-RUN] Verified image. Blank-disk GPT DiskPart script preview:\n" + dp_script)
        return f"Dry-run bare-metal restore verified for {source_path.name} on Disk {target_disk_number}."

    _run_diskpart(dp_script, run_fn, _log)
    _log(f"Restoring {source_path.name} onto newly provisioned {os_l}: ...")
    restore_to_volume(
        source_path,
        f"{os_l}:",
        verify_first=False,
        repair_boot=repair_boot,
        efi_drive=f"{efi_l}:",
        firmware="UEFI",
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        writer_factory=writer_factory,
        boot_runner=None if runner is None else run_fn,
        history_store=history_store,
    )
    return f"Bare-metal GPT restore complete on Disk {target_disk_number} (OS={os_l}:, EFI={efi_l}:)."


def _run_diskpart(script: str, run_fn, log_fn) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        tf.write(script)
        script_path = Path(tf.name)
    try:
        log_fn("Applying partition layout via DiskPart...")
        res = run_fn(["diskpart", "/s", str(script_path)], timeout=180)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "DiskPart failed").strip()
            raise DiskImageError(f"DiskPart failed: {err}")
    finally:
        script_path.unlink(missing_ok=True)


def _pick_free_letters(count: int) -> List[str]:
    candidates = list("WVUTSRQPONMLKJIHGF")
    free = [c for c in candidates if not Path(f"{c}:\\").exists()]
    if len(free) < count:
        return candidates[:count]
    return free[:count]

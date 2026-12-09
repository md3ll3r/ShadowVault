"""NTFS Volume Allocation Bitmap & volatile-file cluster exclusion (FSCTL_GET_VOLUME_BITMAP / FSCTL_GET_RETRIEVAL_POINTERS)."""

from __future__ import annotations

import ctypes
import logging
import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

logger = logging.getLogger("shadowvault.bitmap")

FSCTL_GET_VOLUME_BITMAP = 0x0009006F
FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
ERROR_MORE_DATA = 234
ERROR_HANDLE_EOF = 38

FILE_READ_ATTRIBUTES = 0x00000080
FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Volatile Windows memory/hibernation files that are recreated automatically on boot
DEFAULT_VOLATILE_SYSTEM_FILES = (
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
)

# Optional volatile cache directories (only large files >= min_size_bytes are excluded)
DEFAULT_TEMP_RELATIVE_DIRS = (
    r"Windows\Temp",
    r"Windows\SoftwareDistribution\Download",
    r"$Recycle.Bin",
)


@dataclass
class ExclusionStats:
    files_excluded: int = 0
    clusters_cleared: int = 0
    bytes_excluded: int = 0


@dataclass
class VolumeBitmap:
    """In-memory cluster allocation bitmap for an NTFS volume."""

    bytes_per_cluster: int
    total_clusters: int
    bitmap_bytes: bytearray

    def __post_init__(self) -> None:
        if isinstance(self.bitmap_bytes, bytes):
            self.bitmap_bytes = bytearray(self.bitmap_bytes)

    def clear_cluster_range(self, start_lcn: int, cluster_count: int) -> int:
        """Mark [start_lcn, start_lcn + cluster_count) as unallocated in the in-memory bitmap.

        Returns the number of clusters cleared.
        """
        if start_lcn < 0 or cluster_count <= 0 or start_lcn >= self.total_clusters:
            return 0
        end_lcn = min(start_lcn + cluster_count, self.total_clusters)
        if end_lcn <= start_lcn:
            return 0

        start_byte = start_lcn // 8
        end_byte = (end_lcn - 1) // 8
        start_bit = start_lcn % 8
        end_bit = (end_lcn - 1) % 8

        if start_byte >= len(self.bitmap_bytes):
            return 0
        end_byte = min(end_byte, len(self.bitmap_bytes) - 1)

        if start_byte == end_byte:
            mask = ((1 << (end_bit - start_bit + 1)) - 1) << start_bit
            self.bitmap_bytes[start_byte] &= (~mask) & 0xFF
            return end_lcn - start_lcn

        # Partial first byte
        if start_bit != 0:
            first_mask = (0xFF << start_bit) & 0xFF
            self.bitmap_bytes[start_byte] &= (~first_mask) & 0xFF
            mid_start = start_byte + 1
        else:
            mid_start = start_byte

        # Partial last byte
        if end_bit != 7:
            last_mask = (1 << (end_bit + 1)) - 1
            self.bitmap_bytes[end_byte] &= (~last_mask) & 0xFF
            mid_end = end_byte
        else:
            mid_end = end_byte + 1

        # Zero all full interior bytes in one fast slice assignment
        if mid_end > mid_start:
            self.bitmap_bytes[mid_start:mid_end] = b"\x00" * (mid_end - mid_start)

        return end_lcn - start_lcn

    def is_range_allocated(self, offset_bytes: int, length_bytes: int) -> bool:
        """Return True if ANY cluster overlapping [offset_bytes, offset_bytes + length_bytes) is allocated."""
        if self.bytes_per_cluster <= 0 or length_bytes <= 0:
            return True

        start_cluster = offset_bytes // self.bytes_per_cluster
        end_cluster = (offset_bytes + length_bytes + self.bytes_per_cluster - 1) // self.bytes_per_cluster
        if start_cluster >= self.total_clusters:
            return False
        end_cluster = min(end_cluster, self.total_clusters)
        if end_cluster <= start_cluster:
            return False

        start_byte = start_cluster // 8
        end_byte = (end_cluster - 1) // 8
        start_bit = start_cluster % 8
        end_bit = (end_cluster - 1) % 8

        if start_byte >= len(self.bitmap_bytes):
            return False
        end_byte = min(end_byte, len(self.bitmap_bytes) - 1)

        if start_byte == end_byte:
            mask = ((1 << (end_bit - start_bit + 1)) - 1) << start_bit
            return bool(self.bitmap_bytes[start_byte] & mask)

        if start_bit != 0:
            first_mask = (0xFF << start_bit) & 0xFF
            if self.bitmap_bytes[start_byte] & first_mask:
                return True
            mid_start = start_byte + 1
        else:
            mid_start = start_byte

        if end_bit != 7:
            last_mask = (1 << (end_bit + 1)) - 1
            if self.bitmap_bytes[end_byte] & last_mask:
                return True
            mid_end = end_byte
        else:
            mid_end = end_byte + 1

        if mid_end > mid_start:
            return any(self.bitmap_bytes[mid_start:mid_end])
        return False

    @property
    def allocated_clusters(self) -> int:
        return sum(b.bit_count() for b in self.bitmap_bytes)


def get_bytes_per_cluster(drive_root: str) -> int:
    """Return cluster size in bytes (typically 4096 on NTFS) via GetDiskFreeSpaceW."""
    if os.name != "nt":
        return 4096
    kernel32 = ctypes.windll.kernel32
    spc = ctypes.c_ulong(0)
    bps = ctypes.c_ulong(0)
    free_c = ctypes.c_ulong(0)
    total_c = ctypes.c_ulong(0)
    root = drive_root if drive_root.endswith("\\") else f"{drive_root}\\"
    ok = kernel32.GetDiskFreeSpaceW(
        ctypes.c_wchar_p(root),
        ctypes.byref(spc),
        ctypes.byref(bps),
        ctypes.byref(free_c),
        ctypes.byref(total_c),
    )
    if ok and spc.value > 0 and bps.value > 0:
        return int(spc.value * bps.value)
    return 4096


def query_volume_bitmap(volume_handle: int, drive_root: str) -> Optional[VolumeBitmap]:
    """Query `FSCTL_GET_VOLUME_BITMAP` from an open Windows volume/VSS handle."""
    if os.name != "nt" or not volume_handle:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        bpc = get_bytes_per_cluster(drive_root)
        starting_lcn = ctypes.c_longlong(0)

        probe_size = 16 + 4096
        probe_buf = ctypes.create_string_buffer(probe_size)
        bytes_returned = ctypes.c_ulong(0)

        ok = kernel32.DeviceIoControl(
            ctypes.c_void_p(volume_handle),
            FSCTL_GET_VOLUME_BITMAP,
            ctypes.byref(starting_lcn),
            ctypes.sizeof(starting_lcn),
            probe_buf,
            probe_size,
            ctypes.byref(bytes_returned),
            None,
        )
        err = 0 if ok else kernel32.GetLastError()
        if not ok and err != ERROR_MORE_DATA:
            logger.debug("FSCTL_GET_VOLUME_BITMAP probe failed (Win32 error %s)", err)
            return None

        bitmap_clusters = int.from_bytes(probe_buf.raw[8:16], "little")
        if bitmap_clusters <= 0:
            return None

        needed_bitmap_bytes = (bitmap_clusters + 7) // 8
        full_size = 16 + needed_bitmap_bytes + 64
        full_buf = ctypes.create_string_buffer(full_size)
        bytes_returned = ctypes.c_ulong(0)

        ok2 = kernel32.DeviceIoControl(
            ctypes.c_void_p(volume_handle),
            FSCTL_GET_VOLUME_BITMAP,
            ctypes.byref(starting_lcn),
            ctypes.sizeof(starting_lcn),
            full_buf,
            full_size,
            ctypes.byref(bytes_returned),
            None,
        )
        if not ok2:
            err2 = kernel32.GetLastError()
            logger.debug("FSCTL_GET_VOLUME_BITMAP full read failed (Win32 error %s)", err2)
            return None

        raw_bitmap = bytearray(full_buf.raw[16 : 16 + needed_bitmap_bytes])
        logger.info(
            "Loaded NTFS volume bitmap for %s: %d clusters (%d bytes/cluster)",
            drive_root,
            bitmap_clusters,
            bpc,
        )
        return VolumeBitmap(
            bytes_per_cluster=bpc,
            total_clusters=bitmap_clusters,
            bitmap_bytes=raw_bitmap,
        )
    except Exception as exc:
        logger.debug("Could not query NTFS volume bitmap: %s", exc)
        return None


def get_file_cluster_extents(file_path: str) -> List[Tuple[int, int]]:
    """Return `(start_lcn, cluster_count)` extents for an NTFS file via `FSCTL_GET_RETRIEVAL_POINTERS`.

    Uses `FILE_READ_ATTRIBUTES` so it works even on locked system files like `pagefile.sys` and `hiberfil.sys`.
    """
    if os.name != "nt":
        return []
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(str(file_path)),
        FILE_READ_ATTRIBUTES,
        FILE_SHARE_ALL,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle is None or handle == INVALID_HANDLE_VALUE:
        return []

    extents: List[Tuple[int, int]] = []
    try:
        vcn = 0
        # Buffer for up to 512 extents per ioctl call: 16-byte header + 512 * 16 bytes
        buf_size = 16 + 512 * 16
        out_buf = ctypes.create_string_buffer(buf_size)

        while True:
            start_vcn_in = ctypes.c_longlong(vcn)
            bytes_returned = ctypes.c_ulong(0)
            ok = kernel32.DeviceIoControl(
                ctypes.c_void_p(handle),
                FSCTL_GET_RETRIEVAL_POINTERS,
                ctypes.byref(start_vcn_in),
                ctypes.sizeof(start_vcn_in),
                out_buf,
                buf_size,
                ctypes.byref(bytes_returned),
                None,
            )
            err = 0 if ok else kernel32.GetLastError()
            if not ok and err not in (ERROR_MORE_DATA,):
                break
            if bytes_returned.value < 16:
                break

            extent_count, starting_vcn = struct.unpack_from("<I4xq", out_buf.raw, 0)
            if extent_count == 0:
                break

            prev_vcn = starting_vcn
            offset = 16
            for _ in range(extent_count):
                if offset + 16 > bytes_returned.value:
                    break
                next_vcn, lcn = struct.unpack_from("<qq", out_buf.raw, offset)
                offset += 16
                count = next_vcn - prev_vcn
                if lcn >= 0 and count > 0:
                    extents.append((lcn, count))
                prev_vcn = next_vcn

            vcn = prev_vcn
            if ok:
                break
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))

    return extents


def _iter_large_temp_files(root_dir: Path, min_size_bytes: int = 4 * 1024 * 1024) -> Iterable[Path]:
    """Yield large files inside volatile temp/cache folders (skips small files and symlinks)."""
    search_dirs: List[Path] = [root_dir / rel for rel in DEFAULT_TEMP_RELATIVE_DIRS]
    users_dir = root_dir / "Users"
    if users_dir.is_dir():
        try:
            for user_entry in users_dir.iterdir():
                if user_entry.is_dir() and not user_entry.is_symlink():
                    tdir = user_entry / "AppData" / "Local" / "Temp"
                    if tdir.is_dir():
                        search_dirs.append(tdir)
        except OSError:
            pass

    for d in search_dirs:
        if not d.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(d, followlinks=False):
            for fname in filenames:
                fpath = Path(dirpath) / fname
                try:
                    if not fpath.is_symlink() and fpath.stat().st_size >= min_size_bytes:
                        yield fpath
                except OSError:
                    continue


def apply_volatile_exclusions(
    bitmap: VolumeBitmap,
    volume_root: str,
    *,
    exclude_pagefile_hiberfil: bool = True,
    exclude_temp_files: bool = False,
    min_temp_file_bytes: int = 4 * 1024 * 1024,
    extent_getter=None,
) -> ExclusionStats:
    """Clear clusters of volatile system files (and optionally large Temp files) in `bitmap`."""
    stats = ExclusionStats()
    root_path = Path(volume_root if volume_root.endswith("\\") else f"{volume_root}\\")
    get_extents = extent_getter or get_file_cluster_extents

    targets: List[Path] = []
    if exclude_pagefile_hiberfil:
        for fname in DEFAULT_VOLATILE_SYSTEM_FILES:
            targets.append(root_path / fname)

    if exclude_temp_files:
        targets.extend(_iter_large_temp_files(root_path, min_size_bytes=min_temp_file_bytes))

    for fpath in targets:
        extents = get_extents(str(fpath))
        if not extents:
            continue
        cleared_here = 0
        for start_lcn, count in extents:
            cleared_here += bitmap.clear_cluster_range(start_lcn, count)
        if cleared_here > 0:
            stats.files_excluded += 1
            stats.clusters_cleared += cleared_here

    stats.bytes_excluded = stats.clusters_cleared * bitmap.bytes_per_cluster
    if stats.files_excluded > 0:
        logger.info(
            "Excluded %d volatile file(s) from NTFS bitmap (%.2f MiB cleared)",
            stats.files_excluded,
            stats.bytes_excluded / (1024 * 1024),
        )
    return stats

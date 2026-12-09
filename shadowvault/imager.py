"""Multi-threaded, Zstd/Zlib compressed, bitmap-aware VSS volume imaging engine (.svimg)."""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import shutil
import socket
import struct
import threading
import time
import zlib
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Deque, Dict, List, Optional, Tuple

try:
    from compression import zstd as _zstd  # Python 3.14+ stdlib (PEP 784)

    ZSTD_AVAILABLE = True
except ImportError:
    _zstd = None
    ZSTD_AVAILABLE = False

from .bitmap import VolumeBitmap, apply_volatile_exclusions, query_volume_bitmap
from .config import DEFAULT_CHUNK_SIZE, HistoryEntry, HistoryStore
from .drives import get_drive_info, normalize_drive_letter, validate_backup_paths
from .vss import ShadowCopy, VSSManager
from .winpe import capture_disk_layout

logger = logging.getLogger("shadowvault.imager")

IMAGE_MAGIC = b"SVIMG001"
HEADER_LEN_FMT = "<I"
# Chunk header: chunk_index (Q), raw_size (I), stored_size (I), flags (B), crc32 (I) -> 21 bytes
CHUNK_HEADER_FMT = "<QIIBI"
CHUNK_HEADER_SIZE = struct.calcsize(CHUNK_HEADER_FMT)

FLAG_RAW = 0
FLAG_ZLIB = 1
FLAG_ZERO_SPARSE = 2
FLAG_ZSTD = 3

# Maps compression preset name -> (codec, level)
COMPRESSION_PRESETS: Dict[str, Tuple[str, int]] = {
    "none": ("none", 0),
    "zstd-fast": ("zstd", 1),
    "zstd-balanced": ("zstd", 3),
    "zstd-max": ("zstd", 9),
    "fast": ("zlib", 1),
    "balanced": ("zlib", 6),
    "maximum": ("zlib", 9),
}

# Backwards-compatible map of valid compression mode names
COMPRESSION_LEVELS: Dict[str, int] = {k: v[1] for k, v in COMPRESSION_PRESETS.items()}
DEFAULT_COMPRESSION = "zstd-balanced" if ZSTD_AVAILABLE else "balanced"

# Pre-allocated zero buffer for ultra-fast C-level memcmp zero-block detection
_ZERO_4M = b"\x00" * DEFAULT_CHUNK_SIZE
_ZERO_CRC_4M = zlib.crc32(_ZERO_4M) & 0xFFFFFFFF

# Win32 constants for raw volume/snapshot reading
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
FILE_CURRENT = 1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C


class ImageCancelledError(RuntimeError):
    """Raised when the user cancels an active imaging/verification operation."""


class ImageCorruptError(RuntimeError):
    """Raised when an .svimg file fails integrity verification."""


@dataclass
class ImageProgress:
    phase: str
    bytes_processed: int
    total_bytes: int
    bytes_written: int
    zero_bytes_skipped: int
    elapsed_seconds: float
    throughput_bps: float
    eta_seconds: float
    message: str = ""

    @property
    def percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, (self.bytes_processed / self.total_bytes) * 100.0)


@dataclass
class ImageManifest:
    format_version: str
    image_file: str
    created_at: str
    hostname: str
    source_drive: str
    source_label: str
    source_filesystem: str
    vss_shadow_id: str
    vss_device_object: str
    raw_size_bytes: int
    stored_size_bytes: int
    chunk_size_bytes: int
    chunk_count: int
    zero_chunks: int
    compression: str
    sha256: str
    duration_seconds: float
    source_bitlocker_status: str = "Unknown"
    disk_layout: Dict[str, Any] = field(default_factory=dict)
    bitmap_skipped_chunks: int = 0
    worker_threads: int = 1

    @property
    def compression_ratio(self) -> float:
        if self.raw_size_bytes <= 0:
            return 1.0
        return self.stored_size_bytes / self.raw_size_bytes

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_file(cls, path: Path) -> "ImageManifest":
        manifest_path = manifest_path_for(path)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return cls(**data)


def manifest_path_for(image_path: Path) -> Path:
    """Return the companion .svimg.json manifest path for an .svimg file."""
    p = Path(image_path)
    if p.name.endswith(".svimg.json"):
        return p
    return Path(f"{p}.json")


class Win32RawReader:
    """Read (and skip/seek) raw bytes directly from a Windows VSS device or volume handle."""

    def __init__(self, device_path: str, fallback_size: int = 0) -> None:
        self.device_path = device_path
        self._fallback_size = fallback_size
        self._handle: Optional[int] = None
        self._total_size: int = fallback_size

    def __enter__(self) -> "Win32RawReader":
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(
            ctypes.c_wchar_p(self.device_path),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_SEQUENTIAL_SCAN,
            None,
        )
        if handle is None or handle == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            raise OSError(
                f"CreateFileW failed for {self.device_path!r} (Win32 error {err}). "
                "Ensure ShadowVault is running as Administrator."
            )
        self._handle = handle
        queried = self._query_length()
        if queried > 0:
            self._total_size = queried
        return self

    @property
    def handle(self) -> Optional[int]:
        return self._handle

    def _query_length(self) -> int:
        if self._handle is None:
            return 0
        kernel32 = ctypes.windll.kernel32
        length = ctypes.c_longlong(0)
        bytes_returned = ctypes.c_ulong(0)
        ok = kernel32.DeviceIoControl(
            ctypes.c_void_p(self._handle),
            IOCTL_DISK_GET_LENGTH_INFO,
            None,
            0,
            ctypes.byref(length),
            ctypes.sizeof(length),
            ctypes.byref(bytes_returned),
            None,
        )
        if ok and length.value > 0:
            return int(length.value)
        return self._fallback_size

    @property
    def total_size(self) -> int:
        return self._total_size

    def skip(self, offset_delta: int) -> None:
        """Advance the raw handle by `offset_delta` bytes without reading from disk."""
        if self._handle is None:
            raise OSError("Win32RawReader is closed.")
        kernel32 = ctypes.windll.kernel32
        ok = kernel32.SetFilePointerEx(
            ctypes.c_void_p(self._handle),
            ctypes.c_longlong(offset_delta),
            None,
            ctypes.c_ulong(FILE_CURRENT),
        )
        if not ok:
            err = kernel32.GetLastError()
            raise OSError(f"SetFilePointerEx failed on {self.device_path!r} (Win32 error {err})")

    def read(self, size: int) -> bytes:
        if self._handle is None:
            raise OSError("Win32RawReader is closed.")
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(size)
        bytes_read = ctypes.c_ulong(0)
        ok = kernel32.ReadFile(
            ctypes.c_void_p(self._handle),
            buf,
            ctypes.c_ulong(size),
            ctypes.byref(bytes_read),
            None,
        )
        if not ok:
            err = kernel32.GetLastError()
            if err == 38:
                return b""
            raise OSError(f"ReadFile failed on {self.device_path!r} (Win32 error {err})")
        return buf.raw[: bytes_read.value]

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._handle is not None:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None


def _is_all_zero(data: bytes) -> bool:
    """Ultra-fast C-level check for an all-zero buffer."""
    n = len(data)
    if n == DEFAULT_CHUNK_SIZE:
        return data == _ZERO_4M
    return data.count(0) == n


def _resolve_codec(compression: str) -> Tuple[str, str, int]:
    comp_key = compression.lower().strip()
    if comp_key not in COMPRESSION_PRESETS:
        raise ValueError(f"Unsupported compression mode: {compression!r}")
    codec, level = COMPRESSION_PRESETS[comp_key]
    if codec == "zstd" and not ZSTD_AVAILABLE:
        logger.warning("compression.zstd not available on this Python version; falling back to zlib.")
        return "balanced", "zlib", 6
    return comp_key, codec, level


def _compress_chunk_worker(
    chunk_index: int, raw_chunk: bytes, codec: str, level: int
) -> Tuple[int, int, int, int, bytes, bool]:
    """Compress & CRC32 a single chunk on a worker thread (releases GIL in C)."""
    raw_len = len(raw_chunk)
    if _is_all_zero(raw_chunk):
        crc = _ZERO_CRC_4M if raw_len == DEFAULT_CHUNK_SIZE else (zlib.crc32(raw_chunk) & 0xFFFFFFFF)
        return chunk_index, raw_len, FLAG_ZERO_SPARSE, crc, b"", True

    crc = zlib.crc32(raw_chunk) & 0xFFFFFFFF
    if codec == "zstd" and _zstd is not None:
        compressed = _zstd.compress(raw_chunk, level=level)
        if len(compressed) < raw_len:
            return chunk_index, raw_len, FLAG_ZSTD, crc, compressed, False
        return chunk_index, raw_len, FLAG_RAW, crc, raw_chunk, False

    if codec == "zlib" and level > 0:
        compressed = zlib.compress(raw_chunk, level=level)
        if len(compressed) < raw_len:
            return chunk_index, raw_len, FLAG_ZLIB, crc, compressed, False
        return chunk_index, raw_len, FLAG_RAW, crc, raw_chunk, False

    return chunk_index, raw_len, FLAG_RAW, crc, raw_chunk, False


def _zero_chunk_bytes(size: int) -> bytes:
    if size == DEFAULT_CHUNK_SIZE:
        return _ZERO_4M
    return b"\x00" * size


def write_image_from_stream(
    reader,
    total_size: int,
    output_path: Path,
    *,
    source_drive: str,
    source_label: str = "",
    source_filesystem: str = "NTFS",
    source_bitlocker_status: str = "Unknown",
    disk_layout: Optional[Dict[str, Any]] = None,
    vss_shadow_id: str = "",
    vss_device_object: str = "",
    compression: str = DEFAULT_COMPRESSION,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    workers: Optional[int] = None,
    volume_bitmap: Optional[VolumeBitmap] = None,
    min_free_gb: float = 0.0,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
) -> ImageManifest:
    """Stream raw bytes from `reader` into a multi-threaded compressed `.svimg` archive."""
    comp_key, codec, comp_level = _resolve_codec(compression)
    num_workers = workers if (workers is not None and workers > 0) else max(1, min(os.cpu_count() or 4, 16))
    if codec == "none":
        num_workers = 1

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(output_path.suffix + ".part")

    start_time = time.monotonic()
    created_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    hostname = socket.gethostname()

    header_meta = {
        "format_version": "1.1",
        "created_at": created_at,
        "hostname": hostname,
        "source_drive": source_drive,
        "source_label": source_label,
        "source_filesystem": source_filesystem,
        "vss_shadow_id": vss_shadow_id,
        "vss_device_object": vss_device_object,
        "expected_raw_size": total_size,
        "chunk_size": chunk_size,
        "compression": comp_key,
        "bitmap_enabled": volume_bitmap is not None,
    }
    header_bytes = json.dumps(header_meta, separators=(",", ":")).encode("utf-8")

    sha256 = hashlib.sha256()
    bytes_read_total = 0
    bytes_committed = 0
    bytes_written = 0
    zero_bytes_skipped = 0
    chunk_index = 0
    zero_chunks = 0
    bitmap_skipped_chunks = 0
    last_emit = 0.0
    last_space_check = 0.0
    max_in_flight = max(2, num_workers * 2)

    def _skip_reader(n: int) -> None:
        if hasattr(reader, "skip"):
            reader.skip(n)
        elif hasattr(reader, "seek"):
            reader.seek(n, os.SEEK_CUR)
        else:
            reader.read(n)

    def _drain_one(out_f: BinaryIO, pending: Deque[Future]) -> None:
        nonlocal bytes_committed, bytes_written, zero_chunks, zero_bytes_skipped, last_emit
        idx, raw_len, flags, crc, payload, is_zero = pending.popleft().result()
        if is_zero:
            zero_chunks += 1
            zero_bytes_skipped += raw_len
        chunk_hdr = struct.pack(CHUNK_HEADER_FMT, idx, raw_len, len(payload), flags, crc)
        out_f.write(chunk_hdr)
        if payload:
            out_f.write(payload)
        bytes_committed += raw_len
        bytes_written += CHUNK_HEADER_SIZE + len(payload)

        now = time.monotonic()
        if progress_cb and (now - last_emit >= 0.15 or bytes_committed >= total_size):
            elapsed = max(0.001, now - start_time)
            speed = bytes_committed / elapsed
            eta = (
                (total_size - bytes_committed) / speed
                if (speed > 0 and total_size > bytes_committed)
                else 0.0
            )
            progress_cb(
                ImageProgress(
                    phase=f"Imaging Volume ({comp_key}, {num_workers}T)",
                    bytes_processed=bytes_committed,
                    total_bytes=max(total_size, bytes_committed),
                    bytes_written=bytes_written,
                    zero_bytes_skipped=zero_bytes_skipped,
                    elapsed_seconds=elapsed,
                    throughput_bps=speed,
                    eta_seconds=eta,
                )
            )
            last_emit = now

    try:
        with open(temp_path, "wb", buffering=8 * 1024 * 1024) as out_f:
            out_f.write(IMAGE_MAGIC)
            out_f.write(struct.pack(HEADER_LEN_FMT, len(header_bytes)))
            out_f.write(header_bytes)
            bytes_written += len(IMAGE_MAGIC) + 4 + len(header_bytes)

            pending: Deque[Future] = deque()
            with ThreadPoolExecutor(max_workers=num_workers) as pool:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise ImageCancelledError("Imaging cancelled by user.")

                    # Optional low-space auto-pruning during backup
                    if min_free_gb > 0 and (time.monotonic() - last_space_check >= 5.0):
                        _enforce_free_space_threshold(output_path.parent, source_drive, min_free_gb)
                        last_space_check = time.monotonic()

                    remaining = (total_size - bytes_read_total) if total_size > 0 else chunk_size
                    if total_size > 0 and remaining <= 0:
                        break
                    to_read = min(chunk_size, remaining) if total_size > 0 else chunk_size

                    # Intelligent NTFS Bitmap Skip: never read unallocated free space from disk
                    if volume_bitmap is not None and not volume_bitmap.is_range_allocated(
                        bytes_read_total, to_read
                    ):
                        _skip_reader(to_read)
                        zbytes = _zero_chunk_bytes(to_read)
                        sha256.update(zbytes)
                        zcrc = _ZERO_CRC_4M if to_read == DEFAULT_CHUNK_SIZE else (zlib.crc32(zbytes) & 0xFFFFFFFF)
                        f_zero: Future = Future()
                        f_zero.set_result((chunk_index, to_read, FLAG_ZERO_SPARSE, zcrc, b"", True))
                        pending.append(f_zero)
                        bitmap_skipped_chunks += 1
                        bytes_read_total += to_read
                        chunk_index += 1
                    else:
                        raw_chunk = reader.read(to_read)
                        if not raw_chunk:
                            break
                        sha256.update(raw_chunk)
                        fut = pool.submit(_compress_chunk_worker, chunk_index, raw_chunk, codec, comp_level)
                        pending.append(fut)
                        bytes_read_total += len(raw_chunk)
                        chunk_index += 1

                    while len(pending) >= max_in_flight:
                        _drain_one(out_f, pending)

                while pending:
                    if cancel_event and cancel_event.is_set():
                        raise ImageCancelledError("Imaging cancelled by user.")
                    _drain_one(out_f, pending)

            out_f.flush()
            os.fsync(out_f.fileno())

        if output_path.exists():
            output_path.unlink()
        temp_path.replace(output_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise

    duration = max(0.001, time.monotonic() - start_time)
    manifest = ImageManifest(
        format_version="1.1",
        image_file=output_path.name,
        created_at=created_at,
        hostname=hostname,
        source_drive=source_drive,
        source_label=source_label,
        source_filesystem=source_filesystem,
        vss_shadow_id=vss_shadow_id,
        vss_device_object=vss_device_object,
        raw_size_bytes=bytes_committed,
        stored_size_bytes=output_path.stat().st_size,
        chunk_size_bytes=chunk_size,
        chunk_count=chunk_index,
        zero_chunks=zero_chunks,
        compression=comp_key,
        sha256=sha256.hexdigest(),
        duration_seconds=round(duration, 2),
        source_bitlocker_status=source_bitlocker_status,
        disk_layout=disk_layout or {},
        bitmap_skipped_chunks=bitmap_skipped_chunks,
        worker_threads=num_workers,
    )
    manifest_path = manifest_path_for(output_path)
    manifest_path.write_text(json.dumps(manifest.to_dict(), indent=2), encoding="utf-8")
    return manifest


def _enforce_free_space_threshold(dest_dir: Path, source_drive: str, min_free_gb: float) -> List[Path]:
    """Delete oldest images for `source_drive` if destination free space < `min_free_gb`."""
    if min_free_gb <= 0 or not dest_dir.exists():
        return []
    min_bytes = int(min_free_gb * (1024 ** 3))
    removed: List[Path] = []
    try:
        prefix = f"{normalize_drive_letter(source_drive)[0]}_"
    except ValueError:
        return []

    while shutil.disk_usage(dest_dir).free < min_bytes:
        candidates = sorted(
            (p for p in dest_dir.glob(f"{prefix}*.svimg") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        if not candidates:
            break
        oldest = candidates[0]
        try:
            oldest.unlink(missing_ok=True)
            manifest_path_for(oldest).unlink(missing_ok=True)
            removed.append(oldest)
            logger.warning("Low-space threshold (%.1f GiB) pruned old image: %s", min_free_gb, oldest)
        except OSError:
            break
    return removed


def read_image_header(fp: BinaryIO) -> dict:
    """Read and validate the `.svimg` binary header."""
    magic = fp.read(len(IMAGE_MAGIC))
    if magic != IMAGE_MAGIC:
        raise ImageCorruptError(f"Invalid ShadowVault image magic: {magic!r}")
    hdr_len_raw = fp.read(4)
    if len(hdr_len_raw) < 4:
        raise ImageCorruptError("Truncated image header length.")
    (hdr_len,) = struct.unpack(HEADER_LEN_FMT, hdr_len_raw)
    if hdr_len <= 0 or hdr_len > 10 * 1024 * 1024:
        raise ImageCorruptError(f"Invalid image header length: {hdr_len}")
    hdr_bytes = fp.read(hdr_len)
    if len(hdr_bytes) < hdr_len:
        raise ImageCorruptError("Truncated image header JSON.")
    try:
        return json.loads(hdr_bytes.decode("utf-8"))
    except Exception as exc:
        raise ImageCorruptError(f"Corrupt image header JSON: {exc}") from exc


def iter_image_chunks(fp: BinaryIO):
    """Yield `(chunk_index, raw_bytes)` from an open `.svimg` file after header."""
    expected_index = 0
    while True:
        hdr_raw = fp.read(CHUNK_HEADER_SIZE)
        if not hdr_raw:
            break
        if len(hdr_raw) < CHUNK_HEADER_SIZE:
            raise ImageCorruptError(f"Truncated chunk header at chunk {expected_index}.")
        chunk_index, raw_len, stored_len, flags, expected_crc = struct.unpack(
            CHUNK_HEADER_FMT, hdr_raw
        )
        if chunk_index != expected_index:
            raise ImageCorruptError(
                f"Chunk sequence mismatch: expected {expected_index}, got {chunk_index}."
            )
        payload = fp.read(stored_len) if stored_len > 0 else b""
        if len(payload) < stored_len:
            raise ImageCorruptError(f"Truncated chunk payload at chunk {chunk_index}.")

        if flags == FLAG_ZERO_SPARSE:
            raw_data = _zero_chunk_bytes(raw_len)
        elif flags == FLAG_RAW:
            raw_data = payload
        elif flags == FLAG_ZLIB:
            try:
                raw_data = zlib.decompress(payload)
            except zlib.error as exc:
                raise ImageCorruptError(
                    f"Zlib decompression failed at chunk {chunk_index}: {exc}"
                ) from exc
        elif flags == FLAG_ZSTD:
            if _zstd is None:
                raise ImageCorruptError(
                    "This image uses Zstandard (zstd) compression, which requires Python 3.14+."
                )
            try:
                raw_data = _zstd.decompress(payload)
            except Exception as exc:
                raise ImageCorruptError(
                    f"Zstd decompression failed at chunk {chunk_index}: {exc}"
                ) from exc
        else:
            raise ImageCorruptError(f"Unknown chunk flag {flags} at chunk {chunk_index}.")

        if len(raw_data) != raw_len:
            raise ImageCorruptError(
                f"Chunk {chunk_index} size mismatch: expected {raw_len}, got {len(raw_data)}."
            )

        actual_crc = (
            _ZERO_CRC_4M
            if (flags == FLAG_ZERO_SPARSE and raw_len == DEFAULT_CHUNK_SIZE)
            else (zlib.crc32(raw_data) & 0xFFFFFFFF)
        )
        if actual_crc != expected_crc:
            raise ImageCorruptError(
                f"CRC32 mismatch at chunk {chunk_index}: "
                f"expected {expected_crc:#010x}, got {actual_crc:#010x}."
            )
        yield chunk_index, raw_data
        expected_index += 1


def verify_image(
    image_path: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
) -> Tuple[bool, str, Optional[ImageManifest]]:
    """Verify every chunk CRC32 and full-stream SHA-256 of an `.svimg` archive."""
    image_path = Path(image_path)
    if not image_path.exists():
        raise FileNotFoundError(f"Image file not found: {image_path}")

    manifest: Optional[ImageManifest] = None
    mpath = manifest_path_for(image_path)
    if mpath.exists():
        manifest = ImageManifest.from_file(image_path)

    start_time = time.monotonic()
    sha256 = hashlib.sha256()
    bytes_verified = 0
    chunks_verified = 0

    with open(image_path, "rb", buffering=8 * 1024 * 1024) as fp:
        header = read_image_header(fp)
        total_expected = (
            manifest.raw_size_bytes if manifest else int(header.get("expected_raw_size", 0))
        )
        last_emit = 0.0
        for _, raw_chunk in iter_image_chunks(fp):
            if cancel_event and cancel_event.is_set():
                raise ImageCancelledError("Verification cancelled by user.")
            sha256.update(raw_chunk)
            bytes_verified += len(raw_chunk)
            chunks_verified += 1
            now = time.monotonic()
            if progress_cb and (now - last_emit >= 0.15 or bytes_verified >= total_expected):
                elapsed = max(0.001, now - start_time)
                speed = bytes_verified / elapsed
                eta = (
                    (total_expected - bytes_verified) / speed
                    if (speed > 0 and total_expected > bytes_verified)
                    else 0.0
                )
                progress_cb(
                    ImageProgress(
                        phase="Verifying Image",
                        bytes_processed=bytes_verified,
                        total_bytes=max(total_expected, bytes_verified),
                        bytes_written=0,
                        zero_bytes_skipped=0,
                        elapsed_seconds=elapsed,
                        throughput_bps=speed,
                        eta_seconds=eta,
                    )
                )
                last_emit = now

    digest = sha256.hexdigest()
    if manifest:
        if digest != manifest.sha256:
            raise ImageCorruptError(
                f"SHA-256 mismatch: manifest={manifest.sha256}, actual={digest}"
            )
        if bytes_verified != manifest.raw_size_bytes:
            raise ImageCorruptError(
                f"Raw byte count mismatch: manifest={manifest.raw_size_bytes}, actual={bytes_verified}"
            )
        if chunks_verified != manifest.chunk_count:
            raise ImageCorruptError(
                f"Chunk count mismatch: manifest={manifest.chunk_count}, actual={chunks_verified}"
            )

    return True, f"Verified {chunks_verified} chunks ({bytes_verified:,} bytes), SHA-256 {digest[:16]}...", manifest


def prune_old_images(dest_dir: Path, source_drive: str, keep_count: int) -> List[Path]:
    """Delete oldest `.svimg` (+ `.svimg.json`) backups for `source_drive` exceeding `keep_count`."""
    if keep_count <= 0:
        return []
    prefix = f"{normalize_drive_letter(source_drive)[0]}_"
    dest_dir = Path(dest_dir)
    if not dest_dir.exists():
        return []

    candidates = sorted(
        (p for p in dest_dir.glob(f"{prefix}*.svimg") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed: List[Path] = []
    for old_img in candidates[keep_count:]:
        try:
            old_img.unlink(missing_ok=True)
            manifest_path_for(old_img).unlink(missing_ok=True)
            removed.append(old_img)
            logger.info("Retention policy pruned old image: %s", old_img)
        except OSError as exc:
            logger.warning("Failed to prune %s: %s", old_img, exc)
    return removed


def build_image_filename(source_drive: str, label: str = "") -> str:
    """Create a clean timestamped filename like `C_Windows_20261208_220500.svimg`."""
    letter = normalize_drive_letter(source_drive)[0]
    safe_label = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (label or "Volume")).strip("_")
    safe_label = safe_label[:24] or "Volume"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{letter}_{safe_label}_{stamp}.svimg"


def create_hot_image(
    source_drive: str,
    dest_dir: Path,
    *,
    compression: str = DEFAULT_COMPRESSION,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    workers: Optional[int] = None,
    use_ntfs_bitmap: bool = True,
    exclude_pagefile: bool = True,
    exclude_temp: bool = False,
    keep_count: int = 0,
    min_free_gb: float = 0.0,
    verify_after: bool = False,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
    vss_manager: Optional[VSSManager] = None,
    history_store: Optional[HistoryStore] = None,
) -> ImageManifest:
    """Perform a full hot VSS volume backup to a different drive."""
    src = normalize_drive_letter(source_drive)
    dest_dir = Path(dest_dir)
    validate_backup_paths(src, dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    if min_free_gb > 0:
        _enforce_free_space_threshold(dest_dir, src, min_free_gb)

    drive_info = get_drive_info(src)
    label = drive_info.label if drive_info else ""
    filesystem = drive_info.filesystem if drive_info else "NTFS"
    bl_status = drive_info.bitlocker_status if drive_info else "Unknown"
    fallback_size = drive_info.total_bytes if drive_info else 0
    layout = capture_disk_layout(src)

    output_path = dest_dir / build_image_filename(src, label)
    vss = vss_manager or VSSManager()
    history = history_store or HistoryStore()
    start_time = time.monotonic()

    def _emit(phase: str, msg: str = "") -> None:
        if progress_cb:
            progress_cb(
                ImageProgress(
                    phase=phase,
                    bytes_processed=0,
                    total_bytes=fallback_size,
                    bytes_written=0,
                    zero_bytes_skipped=0,
                    elapsed_seconds=time.monotonic() - start_time,
                    throughput_bps=0.0,
                    eta_seconds=0.0,
                    message=msg,
                )
            )

    try:
        _emit("Creating VSS Snapshot", f"Requesting point-in-time snapshot of {src}...")
        with vss.snapshot_context(src) as shadow:
            _emit("Opening Snapshot Device", f"Reading from {shadow.device_object}...")
            with Win32RawReader(shadow.device_object, fallback_size=fallback_size) as reader:
                bitmap = None
                if use_ntfs_bitmap and filesystem == "NTFS" and reader.handle:
                    _emit("Reading NTFS Bitmap", f"Querying allocated clusters on {src}...")
                    bitmap = query_volume_bitmap(reader.handle, f"{src}\\")
                    if bitmap is not None and (exclude_pagefile or exclude_temp):
                        ex = apply_volatile_exclusions(
                            bitmap,
                            f"{src}\\",
                            exclude_pagefile_hiberfil=exclude_pagefile,
                            exclude_temp_files=exclude_temp,
                        )
                        if ex.files_excluded > 0:
                            _emit(
                                "Reading NTFS Bitmap",
                                f"Excluded {ex.files_excluded} volatile file(s) "
                                f"({ex.bytes_excluded / (1024 * 1024):.1f} MiB skipped).",
                            )
                manifest = write_image_from_stream(
                    reader,
                    reader.total_size,
                    output_path,
                    source_drive=src,
                    source_label=label,
                    source_filesystem=filesystem,
                    source_bitlocker_status=bl_status,
                    disk_layout=layout,
                    vss_shadow_id=shadow.shadow_id,
                    vss_device_object=shadow.device_object,
                    compression=compression,
                    chunk_size=chunk_size,
                    workers=workers,
                    volume_bitmap=bitmap,
                    min_free_gb=min_free_gb,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                )
            _emit("Cleaning Up Snapshot", f"Releasing VSS snapshot {shadow.shadow_id}...")

        if verify_after:
            verify_image(output_path, cancel_event=cancel_event, progress_cb=progress_cb)

        if keep_count > 0:
            prune_old_images(dest_dir, src, keep_count)

        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="backup",
                status="success",
                source=src,
                destination=str(output_path),
                raw_bytes=manifest.raw_size_bytes,
                stored_bytes=manifest.stored_size_bytes,
                duration_seconds=manifest.duration_seconds,
                message=(
                    f"Hot VSS image completed ({manifest.compression}, {manifest.worker_threads}T, "
                    f"ratio {manifest.compression_ratio:.2%})"
                ),
                extra={
                    "sha256": manifest.sha256,
                    "shadow_id": manifest.vss_shadow_id,
                    "bitmap_skipped_chunks": manifest.bitmap_skipped_chunks,
                },
            )
        )
        return manifest
    except ImageCancelledError as exc:
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="backup",
                status="cancelled",
                source=src,
                destination=str(output_path),
                duration_seconds=round(time.monotonic() - start_time, 2),
                message=str(exc),
            )
        )
        raise
    except Exception as exc:
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="backup",
                status="failed",
                source=src,
                destination=str(output_path),
                duration_seconds=round(time.monotonic() - start_time, 2),
                message=str(exc),
            )
        )
        raise

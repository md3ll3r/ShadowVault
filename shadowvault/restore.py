"""Restore engine: write .svimg images to target volumes or extract flat .img files."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .config import HistoryEntry, HistoryStore, is_admin
from .drives import get_drive_info, get_system_drive, normalize_drive_letter
from .imager import (
    ImageCancelledError,
    ImageCorruptError,
    ImageManifest,
    ImageProgress,
    iter_chain_chunks,
    manifest_path_for,
    read_image_header,
    verify_image,
)
from .winpe import is_winpe, repair_bootloader

logger = logging.getLogger("shadowvault.restore")

# Win32 constants for raw volume writing
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_WRITE_THROUGH = 0x80000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_DISMOUNT_VOLUME = 0x00090020


class RestoreError(RuntimeError):
    """Raised when a restore operation is blocked or fails."""


@dataclass
class RestoreResult:
    mode: str  # "volume" | "extract" | "dry_run"
    image_path: str
    target: str
    bytes_written: int
    sha256: str
    duration_seconds: float
    verified: bool
    boot_repaired: bool = False
    boot_repair_output: str = ""


class Win32RawVolumeWriter:
    """Lock, dismount, and write raw sectors to a target Windows volume (e.g., `\\\\.\\E:`)."""

    def __init__(self, drive_letter: str) -> None:
        self.drive_letter = normalize_drive_letter(drive_letter)
        self.device_path = f"\\\\.\\{self.drive_letter}"
        self._handle: Optional[int] = None
        self._locked: bool = False

    def __enter__(self) -> "Win32RawVolumeWriter":
        if os.name != "nt":
            raise RestoreError("Raw volume restore is only supported on Windows.")
        if not is_admin():
            raise RestoreError("Administrator privileges are required for raw volume restore.")

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(
            ctypes.c_wchar_p(self.device_path),
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_WRITE_THROUGH,
            None,
        )
        if handle is None or handle == INVALID_HANDLE_VALUE:
            err = kernel32.GetLastError()
            raise RestoreError(
                f"Failed to open target volume {self.device_path} (Win32 error {err}). "
                "Close any open files/Explorer windows on the target drive and run as Administrator."
            )
        self._handle = handle
        self._ioctl(FSCTL_LOCK_VOLUME, "FSCTL_LOCK_VOLUME")
        self._locked = True
        self._ioctl(FSCTL_DISMOUNT_VOLUME, "FSCTL_DISMOUNT_VOLUME")
        return self

    def _ioctl(self, code: int, name: str) -> None:
        kernel32 = ctypes.windll.kernel32
        bytes_returned = ctypes.c_ulong(0)
        ok = kernel32.DeviceIoControl(
            ctypes.c_void_p(self._handle),
            code,
            None,
            0,
            None,
            0,
            ctypes.byref(bytes_returned),
            None,
        )
        if not ok:
            err = kernel32.GetLastError()
            raise RestoreError(
                f"{name} failed on {self.device_path} (Win32 error {err}). "
                "Ensure no applications or Explorer windows are using the target drive."
            )

    def write(self, data: bytes) -> int:
        if self._handle is None:
            raise RestoreError("Win32RawVolumeWriter is closed.")
        kernel32 = ctypes.windll.kernel32
        written = ctypes.c_ulong(0)
        ok = kernel32.WriteFile(
            ctypes.c_void_p(self._handle),
            data,
            ctypes.c_ulong(len(data)),
            ctypes.byref(written),
            None,
        )
        if not ok or written.value != len(data):
            err = kernel32.GetLastError()
            raise RestoreError(
                f"WriteFile failed on {self.device_path} "
                f"(wrote {written.value}/{len(data)}, Win32 error {err})"
            )
        return int(written.value)

    def flush(self) -> None:
        if self._handle is not None:
            ctypes.windll.kernel32.FlushFileBuffers(ctypes.c_void_p(self._handle))

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._handle is not None:
            kernel32 = ctypes.windll.kernel32
            try:
                self.flush()
            except Exception:
                pass
            if self._locked:
                try:
                    bytes_returned = ctypes.c_ulong(0)
                    kernel32.DeviceIoControl(
                        ctypes.c_void_p(self._handle),
                        FSCTL_UNLOCK_VOLUME,
                        None,
                        0,
                        None,
                        0,
                        ctypes.byref(bytes_returned),
                        None,
                    )
                except Exception:
                    pass
            kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None
            self._locked = False


def validate_restore_target(
    image_path: Path, target_drive: str, *, allow_dry_run: bool = False
) -> ImageManifest:
    """Validate that restoring `image_path` to `target_drive` is safe."""
    image_path = Path(str(image_path).strip().strip('"'))
    if not image_path.exists():
        raise RestoreError(f"Image file does not exist: {image_path}")
    if image_path.is_dir():
        found = sorted(image_path.glob("*.svimg"))
        hint = (
            f" Found {len(found)} .svimg file(s) there, e.g. {found[0]}"
            if found
            else " Please provide the full path to a .svimg file (not a drive letter or folder)."
        )
        raise RestoreError(f"Expected a .svimg file, but got a folder/drive: {image_path}.{hint}")

    target = normalize_drive_letter(target_drive)
    sys_drive = get_system_drive()
    in_winpe = is_winpe()
    if target == sys_drive and not allow_dry_run:
        if in_winpe:
            raise RestoreError(
                f"Refusing to overwrite the active WinPE RAM drive ({sys_drive})."
            )
        raise RestoreError(
            f"Refusing to overwrite the active running OS drive ({sys_drive}). "
            "Boot from your ShadowVault Rescue USB (WinPE/WinRE) to restore the OS partition offline, "
            "or extract the image to a raw .img file."
        )

    image_drive = image_path.resolve().drive.upper()
    if image_drive == target and not allow_dry_run:
        raise RestoreError(
            f"Target drive ({target}) holds the source image file ({image_path}). "
            "Copy the image to another drive before restoring to this volume."
        )

    mpath = manifest_path_for(image_path)
    if not mpath.exists():
        raise RestoreError(f"Image manifest missing: {mpath}")
    manifest = ImageManifest.from_file(image_path)

    if not allow_dry_run:
        info = get_drive_info(target)
        if info is None:
            raise RestoreError(f"Target drive {target} was not found.")
        if info.total_bytes > 0 and info.total_bytes < manifest.raw_size_bytes:
            raise RestoreError(
                f"Target drive {target} ({info.total_bytes:,} bytes) is smaller than "
                f"the source image ({manifest.raw_size_bytes:,} bytes)."
            )

    return manifest


def _stream_restore_to_writer(
    image_path: Path,
    writer,
    *,
    phase_label: str,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
) -> tuple[int, str, float]:
    start_time = time.monotonic()
    mpath = manifest_path_for(image_path)
    manifest = ImageManifest.from_file(image_path) if mpath.exists() else None

    sha256 = hashlib.sha256()
    bytes_written = 0
    last_emit = 0.0

    with open(image_path, "rb") as fp:
        header = read_image_header(fp)
    total_bytes = (
        manifest.raw_size_bytes if manifest else int(header.get("expected_raw_size", 0))
    )
    for _, raw_chunk in iter_chain_chunks(image_path):
        if cancel_event and cancel_event.is_set():
            raise ImageCancelledError("Restore cancelled by user.")
        if writer is not None:
            writer.write(raw_chunk)
        sha256.update(raw_chunk)
        bytes_written += len(raw_chunk)

        now = time.monotonic()
        if progress_cb and (now - last_emit >= 0.15 or bytes_written >= total_bytes):
            elapsed = max(0.001, now - start_time)
            speed = bytes_written / elapsed
            eta = (
                (total_bytes - bytes_written) / speed
                if (speed > 0 and total_bytes > bytes_written)
                else 0.0
            )
            progress_cb(
                ImageProgress(
                    phase=phase_label,
                    bytes_processed=bytes_written,
                    total_bytes=max(total_bytes, bytes_written),
                    bytes_written=bytes_written,
                    zero_bytes_skipped=0,
                    elapsed_seconds=elapsed,
                    throughput_bps=speed,
                    eta_seconds=eta,
                )
            )
            last_emit = now

    digest = sha256.hexdigest()
    if manifest and digest != manifest.sha256:
        raise ImageCorruptError(
            f"Restored stream SHA-256 mismatch: expected {manifest.sha256}, got {digest}"
        )
    duration = round(max(0.001, time.monotonic() - start_time), 2)
    return bytes_written, digest, duration


def restore_to_volume(
    image_path: Path,
    target_drive: str,
    *,
    verify_first: bool = True,
    dry_run: bool = False,
    repair_boot: bool = False,
    efi_drive: Optional[str] = None,
    firmware: str = "ALL",
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
    writer_factory=None,
    boot_runner=None,
    history_store: Optional[HistoryStore] = None,
) -> RestoreResult:
    """Restore a `.svimg` archive directly onto a target Windows volume (or dry-run)."""
    image_path = Path(image_path)
    target = normalize_drive_letter(target_drive)
    history = history_store or HistoryStore()
    start_time = time.monotonic()

    try:
        validate_restore_target(image_path, target, allow_dry_run=dry_run or (writer_factory is not None))

        if verify_first:
            verify_image(image_path, cancel_event=cancel_event, progress_cb=progress_cb)

        if dry_run:
            bytes_written, digest, duration = _stream_restore_to_writer(
                image_path,
                writer=None,
                phase_label="Dry-Run Restore Simulation",
                cancel_event=cancel_event,
                progress_cb=progress_cb,
            )
            mode = "dry_run"
        else:
            factory = writer_factory or Win32RawVolumeWriter
            with factory(target) as writer:
                bytes_written, digest, duration = _stream_restore_to_writer(
                    image_path,
                    writer=writer,
                    phase_label=f"Restoring to {target}",
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                )
            mode = "volume"

        boot_repaired = False
        boot_output = ""
        if repair_boot and not dry_run:
            boot_output = repair_bootloader(
                target, efi_drive=efi_drive, firmware=firmware, runner=boot_runner
            )
            boot_repaired = True

        res = RestoreResult(
            mode=mode,
            image_path=str(image_path),
            target=target,
            bytes_written=bytes_written,
            sha256=digest,
            duration_seconds=duration,
            verified=verify_first,
            boot_repaired=boot_repaired,
            boot_repair_output=boot_output,
        )
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="restore",
                status="success",
                source=str(image_path),
                destination=f"{target} ({mode})",
                raw_bytes=bytes_written,
                stored_bytes=image_path.stat().st_size,
                duration_seconds=duration,
                message=f"Restore ({mode}) completed cleanly.",
                extra={"sha256": digest},
            )
        )
        return res
    except ImageCancelledError as exc:
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="restore",
                status="cancelled",
                source=str(image_path),
                destination=target,
                duration_seconds=round(time.monotonic() - start_time, 2),
                message=str(exc),
            )
        )
        raise
    except Exception as exc:
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="restore",
                status="failed",
                source=str(image_path),
                destination=target,
                duration_seconds=round(time.monotonic() - start_time, 2),
                message=str(exc),
            )
        )
        raise


def extract_to_raw_image(
    image_path: Path,
    output_raw_path: Path,
    *,
    verify_first: bool = False,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[ImageProgress], None]] = None,
    history_store: Optional[HistoryStore] = None,
) -> RestoreResult:
    """Decompress a `.svimg` archive into a standard mountable raw `.img` file."""
    image_path = Path(image_path)
    output_raw_path = Path(output_raw_path)
    output_raw_path.parent.mkdir(parents=True, exist_ok=True)
    history = history_store or HistoryStore()
    start_time = time.monotonic()

    try:
        if verify_first:
            verify_image(image_path, cancel_event=cancel_event, progress_cb=progress_cb)

        with open(output_raw_path, "wb") as out_f:
            bytes_written, digest, duration = _stream_restore_to_writer(
                image_path,
                writer=out_f,
                phase_label="Extracting Raw Image",
                cancel_event=cancel_event,
                progress_cb=progress_cb,
            )
            out_f.flush()
            os.fsync(out_f.fileno())

        res = RestoreResult(
            mode="extract",
            image_path=str(image_path),
            target=str(output_raw_path),
            bytes_written=bytes_written,
            sha256=digest,
            duration_seconds=duration,
            verified=True,
        )
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="extract",
                status="success",
                source=str(image_path),
                destination=str(output_raw_path),
                raw_bytes=bytes_written,
                stored_bytes=image_path.stat().st_size,
                duration_seconds=duration,
                message="Extracted flat raw .img image.",
                extra={"sha256": digest},
            )
        )
        return res
    except Exception as exc:
        output_raw_path.unlink(missing_ok=True)
        history.append(
            HistoryEntry(
                timestamp=HistoryStore.now_iso(),
                operation="extract",
                status="cancelled" if isinstance(exc, ImageCancelledError) else "failed",
                source=str(image_path),
                destination=str(output_raw_path),
                duration_seconds=round(time.monotonic() - start_time, 2),
                message=str(exc),
            )
        )
        raise

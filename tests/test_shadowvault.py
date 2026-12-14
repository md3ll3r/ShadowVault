"""Automated unit and integration tests for ShadowVault."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from shadowvault.bitmap import VolumeBitmap, apply_volatile_exclusions
from shadowvault.bitlocker import (
    BitLockerError,
    BitLockerManager,
    parse_manage_bde_status,
    validate_recovery_key,
)
from shadowvault.config import HistoryStore, format_bytes, format_duration
from shadowvault.disk_imager import (
    DiskBundleManifest,
    DiskImageError,
    DiskPartitionImageEntry,
    GPT_TYPE_EFI,
    GPT_TYPE_MSR,
    GPT_TYPE_RECOVERY,
    bare_metal_restore,
    build_blank_gpt_diskpart_script,
    build_bundle_diskpart_script,
    verify_disk_bundle,
)
from shadowvault.drives import get_system_drive, normalize_drive_letter, validate_backup_paths
from shadowvault.imager import (
    ImageCancelledError,
    ImageCorruptError,
    ImageManifest,
    ZSTD_AVAILABLE,
    find_latest_parent_image,
    index_path_for,
    manifest_path_for,
    prune_old_images,
    resolve_backup_chain,
    verify_image,
    write_image_from_stream,
)
from shadowvault.hardware_prep import (
    HardwarePrepError,
    HardwarePrepManager,
    SysprepError,
    SysprepManager,
)
from shadowvault.rescue import (
    RescueBuildError,
    RescueMediaBuilder,
    USBDriveInfo,
    build_usb_diskpart_script,
    generate_startnet_cmd,
    generate_winpeshl_ini,
    parse_reagentc_winre_location,
)
from shadowvault.restore import (
    RestoreError,
    extract_to_raw_image,
    restore_to_volume,
    validate_restore_target,
)
from shadowvault.scheduler import (
    ScheduledBackupJob,
    SchedulerError,
    TaskSchedulerManager,
    sanitize_job_name,
    validate_time_hhmm,
)
from shadowvault.vss import ShadowCopy, VSSError, VSSManager
from shadowvault.winpe import BootRepairError, repair_bootloader


class TestImagingAndRestoreRoundTrip(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.history = HistoryStore(self.root / "history.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_sample_volume_bytes(self) -> bytes:
        # 64 KiB compressible + 64 KiB all-zeros (sparse) + 64 KiB random-ish + 13 KiB tail
        part1 = (b"SHADOWVAULT-NTFS-BLOCK-" * 3000)[:65536]
        part2 = b"\x00" * 65536
        part3 = os.urandom(65536)
        part4 = b"END-OF-VOLUME" * 1000
        return part1 + part2 + part3 + part4

    def test_write_verify_extract_and_restore_roundtrip(self) -> None:
        raw_data = self._make_sample_volume_bytes()
        expected_sha = hashlib.sha256(raw_data).hexdigest()
        img_path = self.root / "C_Test_20261208.svimg"

        progress_events = []
        manifest = write_image_from_stream(
            io.BytesIO(raw_data),
            len(raw_data),
            img_path,
            source_drive="C:",
            source_label="System",
            source_filesystem="NTFS",
            vss_shadow_id="{11111111-2222-3333-4444-555555555555}",
            vss_device_object=r"\\?\GLOBALROOT\Device\HarddiskVolumeShadowCopy1",
            compression="balanced",
            chunk_size=65536,
            progress_cb=progress_events.append,
        )

        self.assertTrue(img_path.exists())
        self.assertTrue(manifest_path_for(img_path).exists())
        self.assertEqual(manifest.raw_size_bytes, len(raw_data))
        self.assertEqual(manifest.sha256, expected_sha)
        self.assertEqual(manifest.zero_chunks, 1)
        self.assertLess(manifest.stored_size_bytes, manifest.raw_size_bytes)
        self.assertGreaterEqual(len(progress_events), 1)

        # Verify image integrity
        ok, msg, loaded_manifest = verify_image(img_path)
        self.assertTrue(ok)
        self.assertIsNotNone(loaded_manifest)
        self.assertEqual(loaded_manifest.sha256, expected_sha)
        self.assertIn("Verified", msg)

        # Extract to flat raw .img
        extracted = self.root / "restored.img"
        ext_res = extract_to_raw_image(img_path, extracted, history_store=self.history)
        self.assertEqual(ext_res.bytes_written, len(raw_data))
        self.assertEqual(ext_res.sha256, expected_sha)
        self.assertEqual(extracted.read_bytes(), raw_data)

        # Dry-run restore
        dry_res = restore_to_volume(
            img_path, "Z:", dry_run=True, verify_first=True, history_store=self.history
        )
        self.assertEqual(dry_res.mode, "dry_run")
        self.assertEqual(dry_res.bytes_written, len(raw_data))
        self.assertEqual(dry_res.sha256, expected_sha)

        # Mock volume writer restore
        captured = io.BytesIO()

        class _MockWriter:
            def __init__(self, drive: str) -> None:
                self.drive = drive

            def __enter__(self):
                return captured

            def __exit__(self, *args):
                return None

        vol_res = restore_to_volume(
            img_path,
            "Z:",
            verify_first=True,
            writer_factory=_MockWriter,
            history_store=self.history,
        )
        self.assertEqual(vol_res.mode, "volume")
        self.assertEqual(captured.getvalue(), raw_data)
        self.assertEqual(len(self.history.load()), 3)

    def test_corruption_detected_by_verify(self) -> None:
        raw_data = b"A" * 32768 + b"B" * 32768
        img_path = self.root / "corrupt.svimg"
        write_image_from_stream(
            io.BytesIO(raw_data),
            len(raw_data),
            img_path,
            source_drive="D:",
            compression="none",
            chunk_size=16384,
        )
        # Flip a byte near the end of the image
        blob = bytearray(img_path.read_bytes())
        blob[-5] ^= 0xFF
        img_path.write_bytes(bytes(blob))

        with self.assertRaises(ImageCorruptError):
            verify_image(img_path)

    def test_cancellation_cleans_up_part_file(self) -> None:
        raw_data = b"X" * (1024 * 256)
        img_path = self.root / "cancelled.svimg"
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ImageCancelledError):
            write_image_from_stream(
                io.BytesIO(raw_data),
                len(raw_data),
                img_path,
                source_drive="C:",
                chunk_size=16384,
                cancel_event=cancel,
            )
        self.assertFalse(img_path.exists())
        self.assertFalse(img_path.with_suffix(".svimg.part").exists())

    def test_retention_pruning(self) -> None:
        for i in range(5):
            p = self.root / f"C_Vol_2026120{i}_010000.svimg"
            p.write_bytes(b"dummy")
            manifest_path_for(p).write_text("{}", encoding="utf-8")
            os.utime(p, (1000 + i * 10, 1000 + i * 10))
        removed = prune_old_images(self.root, "C:", keep_count=2)
        self.assertEqual(len(removed), 3)
        remaining = list(self.root.glob("C_*.svimg"))
        self.assertEqual(len(remaining), 2)

    def test_multithreaded_zstd_and_ntfs_bitmap_skip(self) -> None:
        # 4 chunks of 64 KiB each: chunk 0 allocated, chunk 1 UNALLOCATED (non-zero junk on disk!),
        # chunk 2 allocated, chunk 3 UNALLOCATED.
        c0 = (b"WINDOWS-SYSTEM32-" * 4000)[:65536]
        c1_junk = b"\xAA" * 65536  # deleted file remnants in unallocated clusters
        c2 = os.urandom(65536)
        c3_junk = b"\xBB" * 65536
        disk_stream = io.BytesIO(c0 + c1_junk + c2 + c3_junk)

        # 4096-byte clusters -> 16 clusters per 64 KiB chunk -> 64 clusters total (8 bytes bitmap)
        # Chunk 0 (bytes 0..1) = 0xFF, Chunk 1 (bytes 2..3) = 0x00,
        # Chunk 2 (bytes 4..5) = 0xFF, Chunk 3 (bytes 6..7) = 0x00
        bitmap = VolumeBitmap(
            bytes_per_cluster=4096,
            total_clusters=64,
            bitmap_bytes=bytes([0xFF, 0xFF, 0x00, 0x00, 0xFF, 0xFF, 0x00, 0x00]),
        )
        self.assertTrue(bitmap.is_range_allocated(0, 65536))
        self.assertFalse(bitmap.is_range_allocated(65536, 65536))
        self.assertTrue(bitmap.is_range_allocated(131072, 65536))
        self.assertFalse(bitmap.is_range_allocated(196608, 65536))

        img_path = self.root / "zstd_bitmap.svimg"
        comp_mode = "zstd-balanced" if ZSTD_AVAILABLE else "balanced"
        manifest = write_image_from_stream(
            disk_stream,
            262144,
            img_path,
            source_drive="C:",
            compression=comp_mode,
            chunk_size=65536,
            workers=4,
            volume_bitmap=bitmap,
        )
        self.assertEqual(manifest.bitmap_skipped_chunks, 2)
        self.assertEqual(manifest.zero_chunks, 2)
        self.assertEqual(manifest.worker_threads, 4)

        ok, _, _ = verify_image(img_path)
        self.assertTrue(ok)

        # Restored stream should have zeros in skipped unallocated chunks and exact bytes in allocated chunks
        extracted = self.root / "zstd_bitmap.img"
        extract_to_raw_image(img_path, extracted, history_store=self.history)
        expected = c0 + (b"\x00" * 65536) + c2 + (b"\x00" * 65536)
        self.assertEqual(extracted.read_bytes(), expected)

    def test_volatile_file_and_temp_cluster_exclusions(self) -> None:
        # 64 allocated clusters (all 0xFF)
        bitmap = VolumeBitmap(
            bytes_per_cluster=4096,
            total_clusters=64,
            bitmap_bytes=bytearray([0xFF] * 8),
        )
        # Create a fake volume root with a large Temp file (>= 1 KiB for test)
        vol_root = self.root / "fake_c"
        (vol_root / "Windows" / "Temp").mkdir(parents=True)
        big_tmp = vol_root / "Windows" / "Temp" / "installer.tmp"
        big_tmp.write_bytes(b"T" * 8192)
        small_tmp = vol_root / "Windows" / "Temp" / "tiny.tmp"
        small_tmp.write_bytes(b"s" * 100)

        def fake_extents(path_str: str):
            low = path_str.lower()
            if low.endswith("pagefile.sys"):
                return [(8, 16)]  # clusters 8..23
            if low.endswith("hiberfil.sys"):
                return [(32, 8)]  # clusters 32..39
            if low.endswith("installer.tmp"):
                return [(48, 8)]  # clusters 48..55
            return []

        stats = apply_volatile_exclusions(
            bitmap,
            str(vol_root),
            exclude_pagefile_hiberfil=True,
            exclude_temp_files=True,
            min_temp_file_bytes=4096,
            extent_getter=fake_extents,
        )
        self.assertEqual(stats.files_excluded, 3)
        self.assertEqual(stats.clusters_cleared, 32)
        self.assertEqual(stats.bytes_excluded, 32 * 4096)
        # Clusters 0..7 still allocated, 8..23 cleared, 32..39 cleared, 48..55 cleared
        self.assertTrue(bitmap.is_range_allocated(0, 8 * 4096))
        self.assertFalse(bitmap.is_range_allocated(8 * 4096, 16 * 4096))
        self.assertFalse(bitmap.is_range_allocated(32 * 4096, 8 * 4096))
        self.assertFalse(bitmap.is_range_allocated(48 * 4096, 8 * 4096))

    def test_incremental_and_differential_chains_and_retention(self) -> None:
        # 4 chunks of 64 KiB each
        c0 = os.urandom(65536)
        c1 = os.urandom(65536)
        c2 = b"\x00" * 65536
        c3 = os.urandom(65536)
        v1 = c0 + c1 + c2 + c3

        full_path = self.root / "C_OS_full_20261209_010000.svimg"
        m_full = write_image_from_stream(
            io.BytesIO(v1), len(v1), full_path, source_drive="C:",
            compression="zstd-balanced" if ZSTD_AVAILABLE else "balanced",
            chunk_size=65536, backup_type="full",
        )
        self.assertTrue(index_path_for(full_path).exists())
        self.assertEqual(m_full.backup_type, "full")

        # Inc1: only chunk 1 changes
        c1_v2 = os.urandom(65536)
        v2 = c0 + c1_v2 + c2 + c3
        inc1_path = self.root / "C_OS_incr_20261209_020000.svimg"
        os.utime(full_path, (1000, 1000))
        parent_inc1 = find_latest_parent_image(self.root, "C:", "incremental")
        self.assertIsNotNone(parent_inc1)
        self.assertEqual(parent_inc1[0], full_path)

        m_inc1 = write_image_from_stream(
            io.BytesIO(v2), len(v2), inc1_path, source_drive="C:",
            compression="zstd-balanced" if ZSTD_AVAILABLE else "balanced",
            chunk_size=65536, backup_type="incremental", parent_image_path=full_path,
        )
        self.assertEqual(m_inc1.unchanged_chunks, 3)
        self.assertLess(m_inc1.stored_size_bytes, m_full.stored_size_bytes)
        os.utime(inc1_path, (2000, 2000))

        # Inc2: only chunk 3 changes
        c3_v3 = os.urandom(65536)
        v3 = c0 + c1_v2 + c2 + c3_v3
        inc2_path = self.root / "C_OS_incr_20261209_030000.svimg"
        m_inc2 = write_image_from_stream(
            io.BytesIO(v3), len(v3), inc2_path, source_drive="C:",
            compression="zstd-balanced" if ZSTD_AVAILABLE else "balanced",
            chunk_size=65536, backup_type="incremental", parent_image_path=inc1_path,
        )
        os.utime(inc2_path, (3000, 3000))
        self.assertEqual(m_inc2.unchanged_chunks, 3)

        # Chain resolution & full verification of Inc2
        chain = resolve_backup_chain(inc2_path)
        self.assertEqual([p.name for p in chain], [full_path.name, inc1_path.name, inc2_path.name])
        ok, _, _ = verify_image(inc2_path)
        self.assertTrue(ok)

        # Extract Inc2 -> must match v3 byte-for-byte
        out_raw = self.root / "restored_v3.img"
        extract_to_raw_image(inc2_path, out_raw, history_store=self.history)
        self.assertEqual(out_raw.read_bytes(), v3)

        # Differential parent lookup must pick full_path (NOT inc2_path)
        parent_diff = find_latest_parent_image(self.root, "C:", "differential")
        self.assertIsNotNone(parent_diff)
        self.assertEqual(parent_diff[0], full_path)

        # Chain-aware retention: keep_count=1 must NOT delete full_path or inc1_path because inc2 depends on them
        removed = prune_old_images(self.root, "C:", keep_count=1)
        self.assertEqual(removed, [])
        self.assertTrue(full_path.exists())
        self.assertTrue(inc1_path.exists())


class TestSafetyGuardrails(unittest.TestCase):
    def test_normalize_drive_letter(self) -> None:
        self.assertEqual(normalize_drive_letter("c"), "C:")
        self.assertEqual(normalize_drive_letter("d:\\"), "D:")
        with self.assertRaises(ValueError):
            normalize_drive_letter("invalid")

    def test_block_same_drive_backup(self) -> None:
        sys_drive = get_system_drive()
        with self.assertRaises(ValueError):
            validate_backup_paths(sys_drive, Path(f"{sys_drive}\\Backups"))

    def test_block_os_drive_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "test.svimg"
            img.write_bytes(b"placeholder")
            sys_drive = get_system_drive()
            with self.assertRaises(RestoreError):
                validate_restore_target(img, sys_drive, allow_dry_run=False)
            # Passing a directory instead of a .svimg file must give a clear error
            with self.assertRaises(RestoreError) as ctx:
                validate_restore_target(Path(td), "Z:", allow_dry_run=True)
            self.assertIn("Expected a .svimg file", str(ctx.exception))


class TestVSSManagerLifecycle(unittest.TestCase):
    def test_snapshot_context_creates_and_cleans_up_even_on_error(self) -> None:
        calls = []

        def fake_runner(cmd, timeout=120):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "MethodName Create" in joined:
                payload = json.dumps(
                    {
                        "ShadowID": "{aaaa-bbbb}",
                        "DeviceObject": r"\\?\GLOBALROOT\Device\HarddiskVolumeShadowCopy99",
                        "VolumeName": r"\\?\Volume{1234}\\",
                        "InstallDate": "2026-12-08",
                        "OriginatingMachine": "TESTPC",
                        "Persistent": False,
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        vss = VSSManager(runner=fake_runner)
        with self.assertRaises(RuntimeError):
            with vss.snapshot_context("C:") as snap:
                self.assertEqual(snap.shadow_id, "{aaaa-bbbb}")
                self.assertIn("HarddiskVolumeShadowCopy99", snap.device_object)
                raise RuntimeError("Simulated mid-backup failure")

        # Verify both Create and Remove-CimInstance were invoked
        self.assertEqual(len(calls), 2)
        self.assertIn("Remove-CimInstance", " ".join(calls[1]))


class TestTaskSchedulerManager(unittest.TestCase):
    def test_create_list_toggle_delete_job(self) -> None:
        commands = []

        def fake_runner(cmd, timeout=30):
            commands.append(cmd)
            if "/Query" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="Status: Ready\nNext Run Time: 12/09/2026 02:00:00\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS", stderr="")

        with tempfile.TemporaryDirectory() as td:
            mgr = TaskSchedulerManager(data_dir=Path(td), runner=fake_runner)
            job = ScheduledBackupJob(
                name="Nightly OS Backup!",
                source_drive="c",
                dest_dir=r"D:\Backups",
                frequency="WEEKLY",
                start_time="2:30",
                day_of_week="SUN",
                compression="balanced",
                keep_count=4,
                verify_after=True,
            )
            saved = mgr.create_job(job)
            self.assertEqual(saved.name, "Nightly_OS_Backup")
            self.assertEqual(saved.source_drive, "C:")
            self.assertEqual(saved.start_time, "02:30")
            self.assertTrue((Path(td) / "jobs" / "Nightly_OS_Backup.cmd").exists())

            jobs = mgr.list_jobs()
            self.assertEqual(len(jobs), 1)
            status = mgr.query_task_status(saved.name)
            self.assertEqual(status["Status"], "Ready")

            mgr.set_enabled(saved.name, False)
            self.assertFalse(mgr.list_jobs()[0].enabled)

            mgr.delete_job(saved.name)
            self.assertEqual(len(mgr.list_jobs()), 0)

    def test_validators(self) -> None:
        self.assertEqual(sanitize_job_name(" My Job! "), "My_Job")
        self.assertEqual(validate_time_hhmm("9:05"), "09:05")
        with self.assertRaises(SchedulerError):
            validate_time_hhmm("25:99")

    def test_formatters(self) -> None:
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(1024 * 1024), "1.00 MiB")
        self.assertEqual(format_duration(65), "01:05")
        self.assertEqual(format_duration(3661), "01:01:01")


class TestBitLockerAwareness(unittest.TestCase):
    SAMPLE_BDE = """
Volume C: [OS]
[OS Volume]
    Size:                 236.70 GB
    BitLocker Version:    2.0
    Conversion Status:    Fully Encrypted
    Percentage Encrypted: 100.0%
    Encryption Method:    XTS-AES 128
    Protection Status:    Protection On
    Lock Status:          Unlocked

Volume E: [BackupUSB]
[Data Volume]
    Size:                 500.00 GB
    Conversion Status:    Fully Encrypted
    Percentage Encrypted: 100.0%
    Encryption Method:    XTS-AES 256
    Protection Status:    Protection On
    Lock Status:          Locked
"""

    def test_parse_manage_bde_status(self) -> None:
        parsed = parse_manage_bde_status(self.SAMPLE_BDE)
        self.assertIn("C:", parsed)
        self.assertIn("E:", parsed)
        self.assertEqual(parsed["C:"].badge, "On (Unlocked)")
        self.assertTrue(parsed["C:"].is_encrypted)
        self.assertFalse(parsed["C:"].is_locked)
        self.assertEqual(parsed["E:"].badge, "Locked")
        self.assertTrue(parsed["E:"].is_locked)

    def test_recovery_key_validation_and_unlock(self) -> None:
        raw_48 = "123456" * 8
        formatted = validate_recovery_key(raw_48)
        self.assertEqual(formatted, "123456-123456-123456-123456-123456-123456-123456-123456")
        with self.assertRaises(BitLockerError):
            validate_recovery_key("short-key")

        seen = []

        def fake_runner(cmd, input_text=None, timeout=30):
            seen.append((cmd, input_text))
            return subprocess.CompletedProcess(cmd, 0, stdout="Unlocked successfully", stderr="")

        bl = BitLockerManager(runner=fake_runner)
        bl.unlock_with_password("e:", "my-secret")
        self.assertEqual(seen[0][0], ["manage-bde", "-unlock", "E:", "-Password"])
        self.assertEqual(seen[0][1], "my-secret\n")

        bl.unlock_with_recovery_key("e:", raw_48)
        self.assertIn("-RecoveryPassword", seen[1][0])


class TestWinPEAndRescueMediaBuilder(unittest.TestCase):
    def test_winpe_allows_offline_c_restore_and_boot_repair(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "os.svimg"
            raw = b"WINDOWS-OS-BYTES" * 1024
            write_image_from_stream(
                io.BytesIO(raw), len(raw), img, source_drive="C:", chunk_size=4096
            )

            boot_cmds = []

            def fake_boot_runner(cmd, timeout=60):
                boot_cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="Boot files created.", stderr="")

            captured = io.BytesIO()

            class _MockWriter:
                def __init__(self, drive: str) -> None:
                    self.drive = drive

                def __enter__(self):
                    return captured

                def __exit__(self, *args):
                    return None

            with patch("shadowvault.restore.is_winpe", return_value=True), patch(
                "shadowvault.restore.get_system_drive", return_value="X:"
            ):
                res = restore_to_volume(
                    img,
                    "C:",
                    verify_first=True,
                    repair_boot=True,
                    efi_drive="S:",
                    firmware="UEFI",
                    writer_factory=_MockWriter,
                    boot_runner=fake_boot_runner,
                    history_store=HistoryStore(Path(td) / "history.json"),
                )
            self.assertEqual(captured.getvalue(), raw)
            self.assertTrue(res.boot_repaired)
            self.assertEqual(boot_cmds[0], ["bcdboot", r"C:\Windows", "/s", "S:", "/f", "UEFI"])

    def test_reagentc_and_diskpart_helpers(self) -> None:
        reagentc_out = (
            "Windows RE status:         Enabled\n"
            r"Windows RE location:       \\?\GLOBALROOT\device\harddisk0\partition4\Recovery\WindowsRE"
            "\n"
        )
        self.assertEqual(
            parse_reagentc_winre_location(reagentc_out),
            r"\\?\GLOBALROOT\device\harddisk0\partition4\Recovery\WindowsRE\Winre.wim",
        )

        # <= 32 GiB -> single FAT32 partition
        small_dp = build_usb_diskpart_script(2, 16 * 1024 ** 3, boot_letter="S")
        self.assertIn("select disk 2", small_dp)
        self.assertIn("format fs=fat32", small_dp)
        self.assertNotIn("format fs=ntfs", small_dp)

        # > 32 GiB -> 2 GiB FAT32 boot + NTFS data partition
        large_dp = build_usb_diskpart_script(2, 64 * 1024 ** 3, boot_letter="S", data_letter="T")
        self.assertIn("size=2048", large_dp)
        self.assertIn("format fs=ntfs", large_dp)
        startnet = generate_startnet_cmd()
        self.assertIn("ShadowVaultRescue.exe", startnet)
        self.assertIn("ShadowVault.exe", startnet)
        self.assertIn("rescue-shell", startnet)

    def test_dism_cleanup_discards_on_failure(self) -> None:
        dism_calls = []

        def fake_runner(cmd, timeout=300):
            dism_calls.append(cmd)
            joined = " ".join(cmd)
            if "/Commit" in joined:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Simulated commit failure")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

        with tempfile.TemporaryDirectory() as td:
            builder = RescueMediaBuilder(runner=fake_runner)
            with self.assertRaises(RescueBuildError):
                builder.customize_boot_wim(
                    r"C:\Fake\Winre.wim",
                    Path(td) / "boot.wim",
                    inject_host_drivers=True,
                )

        # Verify DISM /Discard was called in finally after /Commit failed
        self.assertTrue(any("/Discard" in " ".join(c) for c in dism_calls))

    def test_winpe_ramdisk_bcd_generation_uefi_and_bios(self) -> None:
        cmds = []

        def fake_runner(cmd, timeout=30):
            cmds.append(cmd)
            if "/application" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="The entry {11111111-2222-3333-4444-555555555555} was successfully created.", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="The operation completed successfully.", stderr="")

        with tempfile.TemporaryDirectory() as td:
            builder = RescueMediaBuilder(runner=fake_runner)
            builder.create_winpe_ramdisk_bcd(Path(td) / "EFI" / "Microsoft" / "Boot" / "BCD", uefi=True)
            builder.create_winpe_ramdisk_bcd(Path(td) / "Boot" / "BCD", uefi=False)

        joined_all = "\n".join(" ".join(c) for c in cmds)
        self.assertIn(r"ramdisk=[boot]\sources\boot.wim,{ramdiskoptions}", joined_all)
        self.assertIn(r"ramdisksdipath \Boot\boot.sdi", joined_all)
        self.assertIn(r"\Windows\System32\Boot\winload.efi", joined_all)
        self.assertIn(r"\Windows\System32\Boot\winload.exe", joined_all)
        self.assertIn("winpe Yes", joined_all)
        self.assertIn("startnet.cmd", generate_winpeshl_ini())

    def test_winpe_no_powershell_graceful_fallback(self) -> None:
        from shadowvault.disk_imager import list_physical_disks

        def no_ps_runner(cmd, timeout=30):
            if cmd[0].lower() == "powershell":
                raise FileNotFoundError("powershell.exe not found in WinRE")
            if cmd[0].lower() == "diskpart":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "  Disk ###  Status         Size     Free     Dyn  Gpt\n"
                        "  --------  -------------  -------  -------  ---  ---\n"
                        "  Disk 0    Online          238 GB      0 B        *\n"
                        "  Disk 1    Online          489 GB      0 B        *\n"
                    ),
                    stderr="",
                )
            raise FileNotFoundError(cmd[0])

        builder = RescueMediaBuilder(runner=no_ps_runner)
        self.assertEqual(builder.list_usb_disks(), [])

        disks = list_physical_disks(runner=no_ps_runner)
        self.assertEqual(len(disks), 2)
        self.assertEqual(disks[0].disk_number, 0)
        self.assertEqual(disks[0].partition_style, "GPT")
        self.assertEqual(disks[1].disk_number, 1)


class TestHardwarePrepAndSysprep(unittest.TestCase):
    def test_hardware_prep_injects_drivers_patches_hive_and_unloads(self) -> None:
        cmds = []

        def fake_runner(cmd, timeout=300):
            cmds.append(cmd)
            joined = " ".join(cmd)
            if "\\Select" in joined:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="    Current    REG_DWORD    0x2\n", stderr=""
                )
            if "reg query" in joined and ("storahci" in joined or "stornvme" in joined):
                return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")
            if "reg query" in joined:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not found")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

        mgr = HardwarePrepManager(runner=fake_runner)
        report = mgr.prepare_dissimilar_hardware(
            "E:",
            drivers_dir=Path(r"D:\NewPC_Drivers"),
            enable_generic_storage=True,
            clear_mounted_devices=True,
            repair_boot=True,
        )

        self.assertEqual(report.control_set, "ControlSet002")
        self.assertTrue(report.drivers_injected)
        self.assertEqual(report.services_enabled, ["storahci", "stornvme"])
        self.assertTrue(report.mounted_devices_cleared)
        self.assertTrue(report.boot_repaired)
        # Ensure reg unload was called
        self.assertTrue(any(c[:2] == ["reg", "unload"] for c in cmds))
        # Ensure DISM /Add-Driver was called
        self.assertTrue(any(c[0] == "dism" and "/Add-Driver" in c for c in cmds))

    def test_hardware_prep_unloads_hive_even_on_error(self) -> None:
        cmds = []

        def fake_runner(cmd, timeout=300):
            cmds.append(cmd)
            if "reg" in cmd and "query" in cmd:
                raise RuntimeError("Simulated registry failure")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

        mgr = HardwarePrepManager(runner=fake_runner)
        with self.assertRaises(RuntimeError):
            mgr.prepare_dissimilar_hardware("E:", repair_boot=False)

        self.assertTrue(any(c[:2] == ["reg", "unload"] for c in cmds))

    def test_sysprep_unattend_and_dry_run(self) -> None:
        import xml.etree.ElementTree as ET

        def fake_runner(cmd, timeout=300):
            if "ImageState" in " ".join(cmd):
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="    ImageState    REG_SZ    IMAGE_STATE_COMPLETE\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        sp = SysprepManager(runner=fake_runner)
        pre = sp.preflight_check()
        self.assertTrue(pre.ready)
        self.assertEqual(pre.image_state, "IMAGE_STATE_COMPLETE")

        with tempfile.TemporaryDirectory() as td:
            xml_path = sp.generate_unattend_xml(
                Path(td) / "unattend.xml",
                persist_all_device_installs=False,
                skip_machine_oobe=True,
            )
            self.assertTrue(xml_path.exists())
            root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
            self.assertTrue(root.tag.endswith("unattend"))

            cmd = sp.run_sysprep(
                mode="oobe",
                generalize=True,
                action="shutdown",
                unattend_path=xml_path,
                dry_run=True,
            )
            self.assertIn("/generalize", cmd)
            self.assertIn("/oobe", cmd)
            self.assertIn("/shutdown", cmd)
            self.assertTrue(any(arg.startswith("/unattend:") for arg in cmd))


class TestWholeDiskAndBareMetal(unittest.TestCase):
    def test_blank_gpt_diskpart_script(self) -> None:
        script = build_blank_gpt_diskpart_script(
            1, efi_letter="S", os_letter="W", include_recovery_mb=650
        )
        self.assertIn("select disk 1", script)
        self.assertIn("convert gpt", script)
        self.assertIn("create partition efi size=260", script)
        self.assertIn("create partition msr size=16", script)
        self.assertIn("assign letter=W", script)
        self.assertIn("gpt attributes=0x8000000000000001", script)

    def test_bundle_verify_and_bare_metal_restore_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bundle_dir = Path(td) / "Disk0_Test.svdisk"
            bundle_dir.mkdir()

            efi_bytes = b"EFI-FAT32-BOOT" * 512
            os_bytes = b"WINDOWS-NTFS-DATA" * 1024
            efi_m = write_image_from_stream(
                io.BytesIO(efi_bytes), len(efi_bytes), bundle_dir / "part1_System.svimg", source_drive="Disk0Part1", chunk_size=4096
            )
            os_m = write_image_from_stream(
                io.BytesIO(os_bytes), len(os_bytes), bundle_dir / "part3_C.svimg", source_drive="C:", chunk_size=4096
            )

            bundle = DiskBundleManifest(
                format_version="1.0",
                bundle_name="Disk0_Test.svdisk",
                created_at="2026-12-09T19:00:00",
                hostname="TESTPC",
                disk_number=0,
                friendly_name="NVMe SSD",
                partition_style="GPT",
                disk_size_bytes=256 * 1024 ** 3,
                compression="balanced",
                partitions=[
                    DiskPartitionImageEntry(1, "", "System", GPT_TYPE_EFI, 1048576, 260 * 1024 ** 2, True, "part1_System.svimg", "raw", efi_m.sha256),
                    DiskPartitionImageEntry(2, "", "Reserved", GPT_TYPE_MSR, 273678336, 16 * 1024 ** 2, False, "", "metadata_only", ""),
                    DiskPartitionImageEntry(3, "C:", "Basic", "", 290455552, 200 * 1024 ** 3, True, "part3_C.svimg", "vss", os_m.sha256),
                    DiskPartitionImageEntry(4, "", "Recovery", GPT_TYPE_RECOVERY, 0, 650 * 1024 ** 2, False, "", "metadata_only", ""),
                ],
            )
            (bundle_dir / "disk_manifest.json").write_text(json.dumps(bundle.to_dict(), indent=2), encoding="utf-8")

            ok, msg, loaded = verify_disk_bundle(bundle_dir)
            self.assertTrue(ok)
            self.assertIn("Verified 2 partition", msg)

            dp = build_bundle_diskpart_script(1, loaded, {1: "S", 3: "W", 4: "R"})
            self.assertIn("create partition efi size=260", dp)
            self.assertIn("create partition msr size=16", dp)
            self.assertIn("assign letter=W", dp)
            self.assertIn("gpt attributes=0x8000000000000001", dp)

            # Dry-run bare-metal restore on a mock non-boot disk
            fake_disks_json = json.dumps([
                {"DiskNumber": 1, "FriendlyName": "Blank SSD", "BusType": "NVMe", "PartitionStyle": "RAW", "Size": 512 * 1024 ** 3, "IsBoot": False, "Partitions": []}
            ])
            cmds = []

            def fake_runner(cmd, timeout=180):
                cmds.append(cmd)
                if cmd[0] == "powershell":
                    return subprocess.CompletedProcess(cmd, 0, stdout=fake_disks_json, stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

            dry_msg = bare_metal_restore(bundle_dir, 1, dry_run=True, runner=fake_runner)
            self.assertIn("Dry-run bare-metal restore verified", dry_msg)

            # Live OS disk must be blocked when not in WinPE
            boot_disks_json = json.dumps([
                {"DiskNumber": 0, "FriendlyName": "OS SSD", "BusType": "NVMe", "PartitionStyle": "GPT", "Size": 256 * 1024 ** 3, "IsBoot": True, "Partitions": []}
            ])
            with patch("shadowvault.disk_imager.is_winpe", return_value=False):
                with self.assertRaises(DiskImageError):
                    bare_metal_restore(
                        bundle_dir,
                        0,
                        dry_run=False,
                        runner=lambda cmd, timeout=180: subprocess.CompletedProcess(cmd, 0, stdout=boot_disks_json, stderr=""),
                    )


if __name__ == "__main__":
    unittest.main()

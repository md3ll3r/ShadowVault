"""Command-line interface for ShadowVault (used directly or by Task Scheduler)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from .bitlocker import BitLockerManager
from .config import format_bytes, format_duration, is_admin, setup_logging
from .disk_imager import (
    bare_metal_restore,
    create_whole_disk_image,
    list_physical_disks,
    verify_disk_bundle,
)
from .drives import list_drives
from .imager import (
    BACKUP_TYPES,
    COMPRESSION_LEVELS,
    DEFAULT_COMPRESSION,
    ImageManifest,
    ImageProgress,
    create_hot_image,
    resolve_backup_chain,
    verify_image,
)
from .hardware_prep import HardwarePrepManager, SysprepManager
from .rescue import RescueMediaBuilder
from .rescue_shell import run_rescue_shell
from .restore import extract_to_raw_image, restore_to_volume
from .scheduler import ScheduledBackupJob, TaskSchedulerManager, VALID_DAYS, VALID_FREQUENCIES
from .vss import VSSManager
from .winpe import is_winpe, repair_bootloader


def _cli_progress(p: ImageProgress) -> None:
    speed_mb = p.throughput_bps / (1024 * 1024)
    line = (
        f"\r[{p.phase}] {p.percent:5.1f}% | "
        f"{format_bytes(p.bytes_processed)} / {format_bytes(p.total_bytes)} | "
        f"{speed_mb:6.1f} MiB/s | Elapsed {format_duration(p.elapsed_seconds)} | ETA {format_duration(p.eta_seconds)}   "
    )
    sys.stdout.write(line)
    sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shadowvault",
        description="ShadowVault - Windows VSS Hot PC Imaging, Scheduling & Restore Utility",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("gui", help="Launch the ShadowVault desktop GUI (default)")
    sub.add_parser("drives", help="List available Windows drives and VSS support")
    sub.add_parser("disks", help="List physical disks and all partitions (EFI, MSR, OS, Recovery)")

    p_bak = sub.add_parser("backup", help="Create a hot VSS image of a drive")
    p_bak.add_argument("--source", required=True, help="Source drive letter, e.g. C:")
    p_bak.add_argument("--dest", required=True, help="Destination directory on another drive")
    p_bak.add_argument(
        "--type",
        dest="backup_type",
        default="full",
        choices=list(BACKUP_TYPES),
        help="Backup type: full, incremental, or differential (default: full)",
    )
    p_bak.add_argument(
        "--compression",
        default=DEFAULT_COMPRESSION,
        choices=list(COMPRESSION_LEVELS.keys()),
        help=f"Compression mode (default: {DEFAULT_COMPRESSION})",
    )
    p_bak.add_argument("--threads", type=int, default=None, help="Worker threads for parallel compression (default: auto)")
    p_bak.add_argument("--no-bitmap", action="store_true", help="Disable NTFS volume bitmap free-cluster skipping")
    p_bak.add_argument("--include-pagefile", action="store_true", help="Include pagefile.sys/hiberfil.sys/swapfile.sys (excluded by default)")
    p_bak.add_argument("--exclude-temp", action="store_true", help="Also skip large (>=4 MiB) files in Windows/User Temp & Recycle Bin")
    p_bak.add_argument("--min-free-gb", type=float, default=0.0, help="Auto-prune oldest backups if free space drops below N GiB")
    p_bak.add_argument("--keep", type=int, default=0, help="Retention: keep newest N images (0=unlimited)")
    p_bak.add_argument("--verify", action="store_true", help="Verify image integrity after backup")

    p_ver = sub.add_parser("verify", help="Verify integrity of a .svimg image (including full chain)")
    p_ver.add_argument("--image", required=True, help="Path to .svimg file")

    p_chn = sub.add_parser("chain", help="Inspect the backup chain for an incremental/differential .svimg")
    p_chn.add_argument("--image", required=True, help="Path to .svimg file")

    p_bd = sub.add_parser("backup-disk", help="Image ALL partitions on a physical disk into a .svdisk bundle")
    p_bd.add_argument("--disk", type=int, required=True, help="Physical disk number (from `disks`)")
    p_bd.add_argument("--dest", required=True, help="Destination directory on a different physical drive")
    p_bd.add_argument("--compression", default=DEFAULT_COMPRESSION, choices=list(COMPRESSION_LEVELS.keys()))
    p_bd.add_argument("--verify", action="store_true", help="Verify every partition image after backup")

    p_vd = sub.add_parser("verify-disk", help="Verify all partition images in a .svdisk bundle")
    p_vd.add_argument("--bundle", required=True, help="Path to .svdisk bundle directory")

    p_bm = sub.add_parser("bare-metal-restore", help="Auto-partition a blank physical disk and restore .svimg or .svdisk")
    p_bm.add_argument("--image", required=True, help="Path to .svimg file OR .svdisk bundle directory")
    p_bm.add_argument("--disk", type=int, required=True, help="Target blank physical disk number")
    p_bm.add_argument("--no-boot-repair", action="store_true", help="Skip bcdboot UEFI/BIOS repair")
    p_bm.add_argument("--dry-run", action="store_true", help="Verify & print DiskPart script without wiping disk")
    p_bm.add_argument("--yes", action="store_true", help="Skip interactive confirmation prompt")

    p_res = sub.add_parser("restore", help="Restore a .svimg image to a target volume")
    p_res.add_argument("--image", required=True, help="Path to .svimg file")
    p_res.add_argument("--target", required=True, help="Target drive letter (C: allowed in WinPE)")
    p_res.add_argument("--no-verify", action="store_true", help="Skip pre-restore integrity check")
    p_res.add_argument("--dry-run", action="store_true", help="Simulate restore without writing disk")
    p_res.add_argument("--repair-boot", action="store_true", help="Run bcdboot UEFI/BIOS repair after restore")
    p_res.add_argument("--efi-drive", default=None, help="Optional EFI System Partition letter for bcdboot")
    p_res.add_argument("--yes", action="store_true", help="Skip interactive confirmation prompt")

    p_ext = sub.add_parser("extract", help="Extract a .svimg archive to a flat raw .img file")
    p_ext.add_argument("--image", required=True, help="Path to .svimg file")
    p_ext.add_argument("--output", required=True, help="Output .img file path")

    p_sch = sub.add_parser("schedule", help="Manage scheduled VSS backups")
    sch_sub = p_sch.add_subparsers(dest="schedule_cmd", required=True)
    sch_sub.add_parser("list", help="List scheduled backup jobs")

    p_sc = sch_sub.add_parser("create", help="Create a scheduled backup job")
    p_sc.add_argument("--name", required=True, help="Job name")
    p_sc.add_argument("--source", required=True, help="Source drive, e.g. C:")
    p_sc.add_argument("--dest", required=True, help="Destination folder")
    p_sc.add_argument("--frequency", required=True, choices=list(VALID_FREQUENCIES))
    p_sc.add_argument("--time", default="02:00", help="Start time HH:MM (24-hour)")
    p_sc.add_argument("--day", default="SUN", choices=list(VALID_DAYS), help="Day of week (WEEKLY)")
    p_sc.add_argument("--day-of-month", type=int, default=1, help="Day of month 1-28 (MONTHLY)")
    p_sc.add_argument("--type", dest="backup_type", default="incremental", choices=list(BACKUP_TYPES))
    p_sc.add_argument("--compression", default=DEFAULT_COMPRESSION, choices=list(COMPRESSION_LEVELS.keys()))
    p_sc.add_argument("--keep", type=int, default=5, help="Keep newest N images")
    p_sc.add_argument("--verify", action="store_true")

    p_sd = sch_sub.add_parser("delete", help="Delete a scheduled backup job")
    p_sd.add_argument("--name", required=True)

    p_sr = sch_sub.add_parser("run", help="Trigger a scheduled backup job immediately")
    p_sr.add_argument("--name", required=True)

    p_shd = sub.add_parser("shadows", help="Inspect or delete Windows VSS shadow copies")
    shd_sub = p_shd.add_subparsers(dest="shadow_cmd", required=True)
    shd_sub.add_parser("list", help="List active VSS snapshots")
    p_shd_del = shd_sub.add_parser("delete", help="Delete a VSS snapshot by ShadowID")
    p_shd_del.add_argument("--id", required=True)

    p_bl = sub.add_parser("bitlocker", help="Inspect or unlock BitLocker-encrypted drives")
    bl_sub = p_bl.add_subparsers(dest="bl_cmd", required=True)
    bl_sub.add_parser("status", help="Show BitLocker status for all drives")
    p_bl_u = bl_sub.add_parser("unlock", help="Unlock a BitLocker-encrypted drive")
    p_bl_u.add_argument("--drive", required=True, help="Drive letter, e.g. D:")
    p_bl_u.add_argument("--recovery-key", default=None, help="48-digit BitLocker recovery key")
    p_bl_u.add_argument("--password", action="store_true", help="Prompt interactively for BitLocker password")
    p_bl_k = bl_sub.add_parser("recovery-key", help="Show 48-digit BitLocker recovery password(s) for a drive")
    p_bl_k.add_argument("--drive", required=True, help="Drive letter, e.g. C:")

    p_rsc = sub.add_parser("rescue", help="Build bootable WinRE/WinPE Rescue USB media")
    rsc_sub = p_rsc.add_subparsers(dest="rescue_cmd", required=True)
    rsc_sub.add_parser("info", help="Detect WinRE/ADK boot images and removable USB disks")
    p_rsc_usb = rsc_sub.add_parser("build-usb", help="Create a bootable Rescue USB on a removable USB disk")
    p_rsc_usb.add_argument("--disk", type=int, required=True, help="USB Disk number from `rescue info`")
    p_rsc_usb.add_argument("--python-dir", default=None, help="Optional portable Python directory to embed")
    p_rsc_usb.add_argument("--no-drivers", action="store_true", help="Skip exporting/injecting host drivers")
    p_rsc_usb.add_argument("--yes", action="store_true", help="Skip confirmation prompt")

    p_rsc_wim = rsc_sub.add_parser("build-wim", help="Export a standalone ShadowVault_Rescue.wim for Ventoy")
    p_rsc_wim.add_argument("--output", required=True, help="Output path, e.g. D:\\ShadowVault_Rescue.wim")
    p_rsc_wim.add_argument("--python-dir", default=None, help="Optional portable Python directory to embed")
    p_rsc_wim.add_argument("--no-drivers", action="store_true", help="Skip exporting/injecting host drivers")

    sub.add_parser("rescue-shell", help="Launch interactive WinPE Rescue Restore & BitLocker console")

    p_rd = sub.add_parser("hardware-prep", help="Prepare a restored offline Windows volume for dissimilar hardware")
    p_rd.add_argument("--target", required=True, help="Offline restored Windows drive letter, e.g. C: in WinPE")
    p_rd.add_argument("--drivers", default=None, help="Optional folder containing new hardware .inf drivers")
    p_rd.add_argument("--force-unsigned", action="store_true", help="Allow unsigned drivers during DISM injection")
    p_rd.add_argument("--clear-mounted-devices", action="store_true", help="Clear stale MountedDevices registry keys")
    p_rd.add_argument("--no-boot-repair", action="store_true", help="Skip bcdboot bootloader repair")
    p_rd.add_argument("--efi-drive", default=None, help="Optional EFI partition letter for bcdboot")

    p_sp = sub.add_parser("sysprep", help="Pre-image Sysprep helper for generalized golden images")
    sp_sub = p_sp.add_subparsers(dest="sysprep_cmd", required=True)
    sp_sub.add_parser("check", help="Run Sysprep pre-flight readiness checks")
    p_sp_xml = sp_sub.add_parser("generate-unattend", help="Generate a Sysprep unattend.xml file")
    p_sp_xml.add_argument("--output", required=True, help="Destination path for unattend.xml")
    p_sp_xml.add_argument("--persist-devices", action="store_true", help="Set PersistAllDeviceInstalls=true")
    p_sp_xml.add_argument("--skip-oobe", action="store_true", help="Include OOBE skip settings")
    p_sp_run = sp_sub.add_parser("run", help="Launch Windows Sysprep (/generalize /oobe /shutdown)")
    p_sp_run.add_argument("--mode", default="oobe", choices=["oobe", "audit"])
    p_sp_run.add_argument("--action", default="shutdown", choices=["shutdown", "reboot", "quit"])
    p_sp_run.add_argument("--no-generalize", action="store_true", help="Omit /generalize")
    p_sp_run.add_argument("--unattend", default=None, help="Optional path to unattend.xml")
    p_sp_run.add_argument("--dry-run", action="store_true", help="Print sysprep command without running")
    p_sp_run.add_argument("--yes", action="store_true", help="Skip confirmation prompt")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    setup_logging()
    parser = build_parser()
    args = parser.parse_args(argv)

    cmd = args.command or "gui"
    if cmd == "gui":
        from .gui import launch_gui

        launch_gui()
        return 0

    try:
        if cmd == "drives":
            drives = list_drives()
            print(f"Administrator: {'Yes' if is_admin() else 'No'} | WinPE Mode: {'Yes' if is_winpe() else 'No'}")
            print(f"{'Drive':<8} {'Label':<16} {'FS':<6} {'Type':<10} {'Total':>10} {'Free':>10} {'VSS':<5} {'BitLocker':<14}")
            print("-" * 86)
            for d in drives:
                os_tag = "*" if d.is_system else ""
                print(
                    f"{d.letter + os_tag:<8} {(d.label or 'Local Disk')[:15]:<16} "
                    f"{d.filesystem:<6} {d.drive_type:<10} "
                    f"{format_bytes(d.total_bytes):>10} {format_bytes(d.free_bytes):>10} "
                    f"{'Yes' if d.vss_supported else 'No':<5} {d.bitlocker_status:<14}"
                )
            return 0

        if cmd == "disks":
            disks = list_physical_disks()
            if not disks:
                print("No physical disks detected.")
                return 0
            for d in disks:
                print(d.display_name)
                for p in d.partitions:
                    ltr = p.drive_letter or "(unmounted)"
                    print(
                        f"    Part {p.partition_number}: {ltr:<11} | {p.part_type:<10} | "
                        f"{format_bytes(p.size_bytes):>10} | {p.gpt_type}"
                    )
            return 0

        if cmd == "backup-disk":
            bundle = create_whole_disk_image(
                args.disk,
                Path(args.dest),
                compression=args.compression,
                verify_after=args.verify,
                progress_cb=_cli_progress,
                log_cb=lambda m: print(f"\n{m}"),
            )
            print(f"\nWhole-disk backup complete: {Path(args.dest) / bundle.bundle_name}")
            print(f"Partitions recorded: {len(bundle.partitions)} in {format_duration(bundle.duration_seconds)}")
            return 0

        if cmd == "verify-disk":
            ok, msg, _ = verify_disk_bundle(Path(args.bundle), progress_cb=_cli_progress)
            print(f"\n{msg}")
            return 0 if ok else 1

        if cmd == "bare-metal-restore":
            if not args.dry_run and not args.yes:
                confirm = input(
                    f"WARNING: THIS WILL CLEAN AND REPARTITION ALL DATA ON PHYSICAL DISK {args.disk}.\n"
                    f"Type 'DISK {args.disk}' to continue: "
                ).strip().upper()
                if confirm != f"DISK {args.disk}":
                    print("Bare-metal restore aborted.")
                    return 1
            msg = bare_metal_restore(
                Path(args.image),
                args.disk,
                dry_run=args.dry_run,
                repair_boot=not args.no_boot_repair,
                progress_cb=_cli_progress,
                log_cb=lambda m: print(f"\n{m}"),
            )
            print(f"\n{msg}")
            return 0

        if cmd == "backup":
            manifest = create_hot_image(
                args.source,
                Path(args.dest),
                compression=args.compression,
                backup_type=args.backup_type,
                workers=args.threads,
                use_ntfs_bitmap=not args.no_bitmap,
                exclude_pagefile=not args.include_pagefile,
                exclude_temp=args.exclude_temp,
                keep_count=args.keep,
                min_free_gb=args.min_free_gb,
                verify_after=args.verify,
                progress_cb=_cli_progress,
            )
            print()
            print(f"Backup complete: {Path(args.dest) / manifest.image_file}")
            print(
                f"Raw: {format_bytes(manifest.raw_size_bytes)} -> "
                f"Stored: {format_bytes(manifest.stored_size_bytes)} "
                f"({manifest.compression_ratio:.1%}) in {format_duration(manifest.duration_seconds)}"
            )
            print(f"SHA-256: {manifest.sha256}")
            return 0

        if cmd == "verify":
            ok, msg, _ = verify_image(Path(args.image), progress_cb=_cli_progress)
            print()
            print(msg)
            return 0 if ok else 1

        if cmd == "chain":
            chain = resolve_backup_chain(Path(args.image))
            print(f"Backup chain ({len(chain)} image(s), root -> leaf):")
            for idx, p in enumerate(chain, 1):
                m = ImageManifest.from_file(p)
                print(
                    f"  {idx}. [{m.backup_type.upper():<12}] {p.name} | "
                    f"Stored: {format_bytes(m.stored_size_bytes)} | "
                    f"Unchanged: {m.unchanged_chunks}/{m.chunk_count} chunks | {m.created_at}"
                )
            return 0

        if cmd == "restore":
            if not args.dry_run and not args.yes:
                confirm = input(
                    f"WARNING: This will OVERWRITE all data on {args.target}. "
                    f"Type '{args.target}' to continue: "
                ).strip().upper()
                if confirm != args.target.strip().upper():
                    print("Restore aborted.")
                    return 1
            res = restore_to_volume(
                Path(args.image),
                args.target,
                verify_first=not args.no_verify,
                dry_run=args.dry_run,
                repair_boot=args.repair_boot,
                efi_drive=args.efi_drive,
                progress_cb=_cli_progress,
            )
            print()
            print(
                f"Restore ({res.mode}) complete: {format_bytes(res.bytes_written)} "
                f"in {format_duration(res.duration_seconds)} | SHA-256: {res.sha256}"
            )
            if res.boot_repaired:
                print(f"Bootloader repair: {res.boot_repair_output}")
            return 0

        if cmd == "extract":
            res = extract_to_raw_image(
                Path(args.image),
                Path(args.output),
                progress_cb=_cli_progress,
            )
            print()
            print(
                f"Extracted raw image to {res.target} ({format_bytes(res.bytes_written)}) "
                f"in {format_duration(res.duration_seconds)}"
            )
            return 0

        if cmd == "schedule":
            mgr = TaskSchedulerManager()
            if args.schedule_cmd == "list":
                jobs = mgr.list_jobs()
                if not jobs:
                    print("No scheduled backup jobs configured.")
                    return 0
                for j in jobs:
                    st = mgr.query_task_status(j.name)
                    print(
                        f"- {j.name}: {j.source_drive} -> {j.dest_dir} | "
                        f"{j.frequency} @ {j.start_time} | Keep {j.keep_count} | "
                        f"Status: {st.get('Status', 'Unknown')} | Next: {st.get('Next Run Time', 'N/A')}"
                    )
                return 0
            if args.schedule_cmd == "create":
                job = ScheduledBackupJob(
                    name=args.name,
                    source_drive=args.source,
                    dest_dir=args.dest,
                    frequency=args.frequency,
                    start_time=args.time,
                    day_of_week=args.day,
                    day_of_month=args.day_of_month,
                    compression=args.compression,
                    backup_type=args.backup_type,
                    keep_count=args.keep,
                    verify_after=args.verify,
                )
                mgr.create_job(job)
                print(f"Scheduled job '{job.name}' created ({job.task_name}).")
                return 0
            if args.schedule_cmd == "delete":
                mgr.delete_job(args.name)
                print(f"Scheduled job '{args.name}' deleted.")
                return 0
            if args.schedule_cmd == "run":
                mgr.run_now(args.name)
                print(f"Triggered scheduled job '{args.name}'.")
                return 0

        if cmd == "shadows":
            vss = VSSManager()
            if args.shadow_cmd == "list":
                snaps = vss.list_snapshots()
                if not snaps:
                    print("No active VSS shadow copies found.")
                for s in snaps:
                    print(f"{s.shadow_id} | {s.device_object} | {s.install_date}")
                return 0
            if args.shadow_cmd == "delete":
                vss.delete_snapshot(args.id)
                print(f"Deleted shadow copy {args.id}")
                return 0

        if cmd == "bitlocker":
            bl = BitLockerManager()
            if args.bl_cmd == "status":
                statuses = bl.list_all_statuses()
                if not statuses:
                    print("No BitLocker status available (run as Administrator to query manage-bde).")
                    return 0
                for letter, info in sorted(statuses.items()):
                    print(
                        f"{letter} | {info.badge:<15} | {info.conversion_status} "
                        f"({info.percentage_encrypted:.0f}%) | {info.encryption_method}"
                    )
                return 0
            if args.bl_cmd == "unlock":
                if args.recovery_key:
                    print(bl.unlock_with_recovery_key(args.drive, args.recovery_key))
                else:
                    import getpass

                    pwd = getpass.getpass(f"BitLocker password for {args.drive}: ")
                    print(bl.unlock_with_password(args.drive, pwd))
                return 0
            if args.bl_cmd == "recovery-key":
                keys = bl.get_recovery_passwords(args.drive)
                if not keys:
                    print(f"No BitLocker recovery passwords found on {args.drive}.")
                for k in keys:
                    print(f"Recovery Key ({args.drive}): {k}")
                return 0

        if cmd == "rescue":
            builder = RescueMediaBuilder()
            if args.rescue_cmd == "info":
                sources = builder.find_boot_image_sources()
                print("Detected WinRE / WinPE Boot Image Sources:")
                if not sources:
                    print("  None found (run as Administrator to inspect WinRE recovery partition).")
                for s in sources:
                    print(f"  - [{s.kind}] {s.path} (BitLocker native: {'Yes' if s.bitlocker_native else 'No'})")
                print("\nDetected Removable USB Disks:")
                usbs = builder.list_usb_disks()
                if not usbs:
                    print("  No removable USB disks detected.")
                for u in usbs:
                    print(f"  - {u.display_name}")
                return 0
            if args.rescue_cmd == "build-usb":
                usbs = {u.disk_number: u for u in builder.list_usb_disks()}
                if args.disk not in usbs:
                    print(f"Error: Disk {args.disk} is not a detected removable USB disk.", file=sys.stderr)
                    return 1
                target_usb = usbs[args.disk]
                if not args.yes:
                    confirm = input(
                        f"WARNING: ALL DATA ON {target_usb.display_name} WILL BE ERASED.\n"
                        f"Type 'DISK {target_usb.disk_number}' to continue: "
                    ).strip().upper()
                    if confirm != f"DISK {target_usb.disk_number}":
                        print("Aborted.")
                        return 1
                msg = builder.build_rescue_usb(
                    target_usb,
                    inject_host_drivers=not args.no_drivers,
                    python_runtime_dir=Path(args.python_dir) if args.python_dir else None,
                    progress_cb=print,
                )
                print(msg)
                return 0
            if args.rescue_cmd == "build-wim":
                out = builder.build_rescue_wim_for_ventoy(
                    Path(args.output),
                    inject_host_drivers=not args.no_drivers,
                    python_runtime_dir=Path(args.python_dir) if args.python_dir else None,
                    progress_cb=print,
                )
                print(f"Ventoy Rescue WIM ready: {out}")
                return 0

        if cmd == "rescue-shell":
            return run_rescue_shell()

        if cmd == "hardware-prep":
            mgr = HardwarePrepManager()
            report = mgr.prepare_dissimilar_hardware(
                args.target,
                drivers_dir=Path(args.drivers) if args.drivers else None,
                force_unsigned=args.force_unsigned,
                enable_generic_storage=True,
                clear_mounted_devices=args.clear_mounted_devices,
                repair_boot=not args.no_boot_repair,
                efi_drive=args.efi_drive,
                progress_cb=print,
            )
            print(
                f"Dissimilar hardware prep succeeded on {report.target_drive} ({report.control_set}) | "
                f"BOOT_START enabled: {', '.join(report.services_enabled) or 'None'}"
            )
            return 0

        if cmd == "sysprep":
            sp = SysprepManager()
            if args.sysprep_cmd == "check":
                res = sp.preflight_check()
                print(f"Sysprep Ready: {'Yes' if res.ready else 'No'}")
                print(f"Admin: {res.is_admin} | ImageState: {res.image_state} | BitLocker: {res.bitlocker_status}")
                for b in res.blockers:
                    print(f"  [BLOCKER] {b}")
                for w in res.warnings:
                    print(f"  [WARNING] {w}")
                return 0 if res.ready else 1
            if args.sysprep_cmd == "generate-unattend":
                out = sp.generate_unattend_xml(
                    Path(args.output),
                    persist_all_device_installs=args.persist_devices,
                    skip_machine_oobe=args.skip_oobe,
                )
                print(f"Generated Sysprep unattend.xml at {out}")
                return 0
            if args.sysprep_cmd == "run":
                if not args.dry_run and not args.yes:
                    confirm = input(
                        "WARNING: Sysprep will generalize Windows and shut down/reboot this PC.\n"
                        "Type 'SYSPREP' to continue: "
                    ).strip().upper()
                    if confirm != "SYSPREP":
                        print("Sysprep aborted.")
                        return 1
                ran = sp.run_sysprep(
                    mode=args.mode,
                    generalize=not args.no_generalize,
                    action=args.action,
                    unattend_path=Path(args.unattend) if args.unattend else None,
                    dry_run=args.dry_run,
                )
                print(f"{'[DRY-RUN] ' if args.dry_run else ''}Command: {' '.join(ran)}")
                return 0

    except Exception as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

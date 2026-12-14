"""Interactive WinPE / WinRE Rescue Console for offline OS restore & BitLocker unlock."""

from __future__ import annotations

import getpass
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from .bitlocker import BitLockerManager
from .config import format_bytes, format_duration
from .disk_imager import bare_metal_restore, list_physical_disks
from .drives import list_drives
from .imager import ImageManifest, ImageProgress, manifest_path_for, verify_image
from .hardware_prep import HardwarePrepManager
from .restore import restore_to_volume
from .winpe import is_winpe, repair_bootloader


def _print_progress(p: ImageProgress) -> None:
    speed = p.throughput_bps / (1024 * 1024)
    sys.stdout.write(
        f"\r[{p.phase}] {p.percent:5.1f}% | "
        f"{format_bytes(p.bytes_processed)} / {format_bytes(p.total_bytes)} | "
        f"{speed:5.1f} MiB/s | Elapsed {format_duration(p.elapsed_seconds)} | ETA {format_duration(p.eta_seconds)}   "
    )
    sys.stdout.flush()


def _scan_backups(include_bundles: bool = False) -> list[Path]:
    """Scan mounted drives (root + 2 levels deep) for `.svimg` (and optionally `.svdisk`) backups."""
    found: list[Path] = []
    seen: set[Path] = set()
    for d in list_drives():
        root = Path(d.root_path)
        if not root.exists():
            continue
        # Check root and immediate subdirectories (e.g. G:\, G:\Backups\, G:\ShadowVault\)
        search_dirs = [root]
        try:
            for child in root.iterdir():
                if child.is_dir() and not child.name.startswith("$") and child.name.lower() not in (
                    "windows", "program files", "program files (x86)", "programdata", "system volume information"
                ):
                    if include_bundles and child.name.lower().endswith(".svdisk"):
                        rp = child.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            found.append(child)
                    else:
                        search_dirs.append(child)
        except OSError:
            pass

        for sdir in search_dirs:
            try:
                for p in sdir.glob("*.svimg"):
                    if p.is_file():
                        rp = p.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            found.append(p)
                if include_bundles:
                    for b in sdir.glob("*.svdisk"):
                        if b.is_dir():
                            rp = b.resolve()
                            if rp not in seen:
                                seen.add(rp)
                                found.append(b)
            except OSError:
                continue
    return sorted(found, key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)


def _prompt_backup_path(*, include_bundles: bool = False) -> Optional[Path]:
    """Let the user pick a discovered `.svimg`/`.svdisk` by number or enter a path manually."""
    print("\nScanning mounted drives for ShadowVault backups...")
    backups = _scan_backups(include_bundles=include_bundles)
    if backups:
        for i, p in enumerate(backups, 1):
            if p.is_dir():
                print(f"  [{i}] {p}  (Whole-Disk Bundle)")
            else:
                size_str = format_bytes(p.stat().st_size)
                extra = ""
                mpath = manifest_path_for(p)
                if mpath.exists():
                    try:
                        m = ImageManifest.from_file(p)
                        extra = f", {m.backup_type.upper()}, src {m.source_drive}"
                    except Exception:
                        pass
                print(f"  [{i}] {p}  ({size_str}{extra})")
        print("  [M] Enter full path manually")
        sel = input("Select backup number (or M) [1]: ").strip() or "1"
        if sel.upper() != "M":
            try:
                idx = int(sel) - 1
                if 0 <= idx < len(backups):
                    return backups[idx]
            except ValueError:
                pass
            print("Invalid selection.")
            return None
    else:
        print("  No .svimg backups auto-detected in drive roots/subfolders.")

    raw = input("Full path to .svimg file (e.g. G:\\Backups\\C_OS_full_....svimg): ").strip().strip('"')
    if not raw:
        return None
    p = Path(raw)
    if p.is_dir() and not (include_bundles and p.name.lower().endswith(".svdisk")):
        sub_imgs = sorted(p.glob("*.svimg"), key=lambda x: x.stat().st_mtime, reverse=True)
        if not sub_imgs:
            print(f"No .svimg files found inside {p}.")
            return None
        print(f"\nFound {len(sub_imgs)} backup(s) in {p}:")
        for i, f in enumerate(sub_imgs, 1):
            print(f"  [{i}] {f.name} ({format_bytes(f.stat().st_size)})")
        pick = input("Select number [1]: ").strip() or "1"
        try:
            idx = int(pick) - 1
            if 0 <= idx < len(sub_imgs):
                return sub_imgs[idx]
        except ValueError:
            pass
        return None
    return p


def run_rescue_shell() -> int:
    """Interactive console wizard designed to run inside WinRE / WinPE boot media."""
    bl = BitLockerManager()
    in_pe = is_winpe()

    print("=" * 68)
    print("  ShadowVault Rescue Environment (Offline Restore & BitLocker)")
    print(f"  Mode: {'WinPE / WinRE (Offline OS Restore Enabled)' if in_pe else 'Standard Windows'}")
    print("=" * 68)

    while True:
        print(
            "\nSelect an option:\n"
            "  [1] List Drives, Physical Disks & BitLocker Status\n"
            "  [2] Unlock a BitLocker-Encrypted Drive (Password or Recovery Key)\n"
            "  [3] Verify a .svimg Backup Image\n"
            "  [4] Restore a .svimg Backup to an Existing Volume (+ Optional Boot Repair)\n"
            "  [5] Bare-Metal Restore to a Blank Physical Disk (.svimg or .svdisk)\n"
            "  [6] Dissimilar Hardware Prep (Inject Drivers + Storage Hive Fix)\n"
            "  [7] Repair Windows Bootloader (bcdboot)\n"
            "  [8] Reboot PC (wpeutil reboot)\n"
            "  [9] Open Command Prompt (cmd.exe)\n"
            "  [0] Exit\n"
        )
        choice = input("Choice > ").strip()

        try:
            if choice == "1":
                drives = list_drives()
                print(f"\n{'Drive':<8} {'Label':<18} {'FS':<6} {'Total':>10} {'Free':>10} {'BitLocker':<16}")
                print("-" * 74)
                for d in drives:
                    print(
                        f"{d.letter:<8} {(d.label or 'Local Disk')[:17]:<18} "
                        f"{d.filesystem:<6} {format_bytes(d.total_bytes):>10} "
                        f"{format_bytes(d.free_bytes):>10} {d.bitlocker_status:<16}"
                    )

            elif choice == "2":
                drv = input("Drive letter to unlock (e.g. D:): ").strip()
                method = input("Unlock via [P]assword or [R]ecovery Key (48-digit)? [R]: ").strip().upper() or "R"
                if method == "P":
                    pwd = getpass.getpass("BitLocker Password: ")
                    out = bl.unlock_with_password(drv, pwd)
                else:
                    key = input("48-digit BitLocker Recovery Key: ").strip()
                    out = bl.unlock_with_recovery_key(drv, key)
                print(out)

            elif choice == "3":
                img_path = _prompt_backup_path(include_bundles=False)
                if not img_path:
                    continue
                _, msg, _ = verify_image(img_path, progress_cb=_print_progress)
                print(f"\n{msg}")

            elif choice == "4":
                img_path = _prompt_backup_path(include_bundles=False)
                if not img_path:
                    continue
                tgt = input("Target drive letter to overwrite (e.g. C: in WinPE, E: in Windows): ").strip()
                dry = input("Dry-run simulation only? [y/N]: ").strip().lower() == "y"
                rep = input("Run Windows bootloader repair (bcdboot) after restore? [Y/n]: ").strip().lower() != "n"
                if not dry:
                    confirm = input(f"WARNING: ALL DATA ON {tgt.upper()} WILL BE OVERWRITTEN. Type {tgt.upper()} to confirm: ").strip().upper()
                    if confirm != tgt.strip().upper():
                        print("Restore cancelled.")
                        continue
                res = restore_to_volume(
                    img_path,
                    tgt,
                    verify_first=True,
                    dry_run=dry,
                    repair_boot=(rep and not dry),
                    progress_cb=_print_progress,
                )
                print(
                    f"\nRestore ({res.mode}) complete: {format_bytes(res.bytes_written)} "
                    f"in {format_duration(res.duration_seconds)} | SHA-256: {res.sha256}"
                )

            elif choice == "5":
                disks = list_physical_disks()
                print("\nPhysical Disks:")
                for d in disks:
                    print(f"  {d.display_name}")
                src_path = _prompt_backup_path(include_bundles=True)
                if not src_path:
                    continue
                disk_num = int(input("Target blank Physical Disk number (e.g. 0 or 1): ").strip())
                dry = input("Dry-run preview only (do not wipe disk)? [y/N]: ").strip().lower() == "y"
                if not dry:
                    confirm = input(f"WARNING: ALL PARTITIONS ON DISK {disk_num} WILL BE WIPED. Type 'DISK {disk_num}': ").strip().upper()
                    if confirm != f"DISK {disk_num}":
                        print("Bare-metal restore cancelled.")
                        continue
                msg = bare_metal_restore(
                    src_path,
                    disk_num,
                    dry_run=dry,
                    repair_boot=True,
                    progress_cb=_print_progress,
                    log_cb=lambda m: print(f"\n{m}"),
                )
                print(f"\n{msg}")

            elif choice == "6":
                tgt = input("Restored offline Windows drive letter (e.g. C:): ").strip()
                drv_dir = input("Optional folder containing new PC NVMe/storage .inf drivers (leave blank to skip): ").strip().strip('"')
                clr_md = input("Clear stale MountedDevices entries? [y/N]: ").strip().lower() == "y"
                rep_boot = input("Repair UEFI/BIOS bootloader (bcdboot) too? [Y/n]: ").strip().lower() != "n"
                mgr = HardwarePrepManager()
                report = mgr.prepare_dissimilar_hardware(
                    tgt,
                    drivers_dir=Path(drv_dir) if drv_dir else None,
                    enable_generic_storage=True,
                    clear_mounted_devices=clr_md,
                    repair_boot=rep_boot,
                    progress_cb=print,
                )
                print(
                    f"\nDissimilar hardware prep finished on {report.target_drive} ({report.control_set}): "
                    f"Enabled BOOT_START on {report.services_enabled}"
                )

            elif choice == "7":
                tgt = input("Restored Windows drive letter (e.g. C:): ").strip()
                efi = input("EFI/System partition letter (leave blank for auto): ").strip() or None
                fw = input("Firmware mode [ALL/UEFI/BIOS] (default ALL): ").strip() or "ALL"
                out = repair_bootloader(tgt, efi_drive=efi, firmware=fw)
                print(out)

            elif choice == "8":
                if os.name == "nt":
                    if is_winpe():
                        subprocess.call(["wpeutil", "reboot"])
                    else:
                        print("Not in WinPE; skipping wpeutil reboot.")
                else:
                    print("Reboot is only available in Windows PE.")

            elif choice == "9":
                if os.name == "nt":
                    subprocess.call(["cmd.exe"])
                else:
                    print("cmd.exe is only available on Windows.")

            elif choice == "0":
                return 0
            else:
                print("Unknown option.")
        except Exception as exc:
            print(f"\nError: {exc}")

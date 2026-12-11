# ShadowVault — Windows VSS Hot PC Imaging, Scheduling & Restore Utility

> **Need step-by-step walkthroughs?** See the full **[User Guide & Recovery Scenarios (`docs/HELP.md`)](docs/HELP.md)** covering hot backups, incremental chains, Rescue USB creation, bare-metal blank-SSD recovery, dissimilar hardware prep, and BitLocker troubleshooting.

ShadowVault is a native Windows PC disk/volume imaging application powered by the **Windows Volume Shadow Copy Service (VSS)**. It lets you capture live ("hot") point-in-time volume images of your running Windows system or data drives to another drive, automate recurring backups with **Windows Task Scheduler**, verify archive integrity, and restore volumes or extract flat `.img` files.

## Features

- **Hot Live Imaging via VSS**: Creates a point-in-time `ClientAccessible` shadow copy (`Win32_ShadowCopy`) of the live source volume, reads raw sectors directly from `\\?\GLOBALROOT\Device\HarddiskVolumeShadowCopyN` via Win32 `CreateFileW`, and guarantees snapshot cleanup even if cancelled or interrupted.
- **Multi-Threaded Zstd/Zlib Compression + Incremental & Differential Chains**:
  - 4 MiB chunked streaming with 12-core parallel `zstd` (Python 3.14 built-in) or `zlib` compression.
  - **Incremental & Differential Backups**: Saves a lightweight SHA-256 chunk index (`.svimg.idx`) and writes only changed blocks (`FLAG_UNCHANGED_REF`) for fast daily backups, with transparent chain-aware verification, extraction, restore, and retention pruning.
  - **NTFS Bitmap & Volatile Exclusions**: Uses `FSCTL_GET_VOLUME_BITMAP` + `FSCTL_GET_RETRIEVAL_POINTERS` to skip unallocated free space, `pagefile.sys` / `hiberfil.sys` / `swapfile.sys`, and optionally large Temp/Recycle Bin files.
  - Per-chunk CRC32 + full-stream SHA-256 checksums saved in a human-readable `.svimg.json` manifest.
- **Scheduled Backups**: Native **Windows Task Scheduler** integration (`\ShadowVault\<JobName>`) supporting `DAILY`, `WEEKLY`, `MONTHLY`, and `ONSTART` schedules with automatic retention pruning (`--keep N`).
- **Restore & Extract**:
  - **Direct Volume Restore**: Locks and dismounts the target volume (`FSCTL_LOCK_VOLUME` / `FSCTL_DISMOUNT_VOLUME`) and writes verified sectors directly to a non-OS drive. Includes hard safety guardrails blocking overwrites of the active running OS drive (`%SystemDrive%`) and a **Dry-Run Simulation** mode.
  - **Extract to Raw `.img`**: Reconstructs any `.svimg` archive into a standard mountable/flashable raw disk image.
- **BitLocker Awareness**:
  - Detects BitLocker status (`On (Unlocked)`, `Locked`, `Suspended`, `Off`) across all volumes via `manage-bde`.
  - Records BitLocker metadata & disk GPT/MBR partition layout in `.svimg.json` and warns when imaging an encrypted drive to a non-encrypted destination.
  - Built-in **Unlock BitLocker Drive** (Password or 48-digit Recovery Key) and **View Recovery Key** helpers — both in Windows and inside the WinPE Rescue USB!
- **Bootable Rescue USB (WinRE / WinPE) & Offline OS Restore**:
  - Uses your PC's built-in **Windows Recovery Environment (`winre.wim`)** (which natively includes BitLocker `manage-bde` and `fvevol.sys`) or Windows ADK WinPE.
  - Exports and injects your PC's storage/NVMe/USB drivers into `boot.wim` via DISM so the Rescue USB sees internal SSDs and external drives.
  - Formats a UEFI/BIOS bootable USB drive (strictly restricted to USB-bus disks) and auto-launches the interactive **ShadowVault Rescue Shell** on boot.
  - Automatically detects WinPE (`X:\`), unlocks offline restore to `C:\`, and optionally repairs the UEFI/BIOS bootloader with `bcdboot`.
- **Whole-Disk Multi-Partition Imaging (`.svdisk`) & Bare-Metal Blank-Disk Restore**:
  - **Whole-Disk Backup**: Images **all partitions** on a physical disk (EFI System Partition, MSR metadata, `C:` OS via live VSS, secondary data partitions, and WinRE Recovery partition) into a self-verifying `.svdisk` bundle.
  - **Bare-Metal Blank-Disk Restore**: Automatically cleans & provisions a fresh GPT layout (260 MB FAT32 EFI + 16 MB MSR + Primary NTFS + Recovery) on a blank replacement SSD from either a single `.svimg` or a full `.svdisk` bundle, restores all partition images, and repairs the UEFI bootloader with `bcdboot`.
- **Dissimilar Hardware Restore (Offline Hardware Prep + Sysprep)**:
  - **Offline Hardware Prep (Works on Any Hot VSS Backup)**: Injects new motherboard/NVMe/RAID `.inf` drivers offline via `DISM`, loads the restored `SYSTEM` registry hive (`reg load`) to set built-in generic storage drivers (`storahci`, `stornvme`, `pciide`, `iaStorV`) to `BOOT_START (0)`, optionally clears stale `MountedDevices`, and repairs UEFI/BIOS boot files (`bcdboot`).
  - **Pre-Image Sysprep Helper**: For intentional golden-image migrations — runs pre-flight checks (Admin, `ImageState`, BitLocker), generates a valid `unattend.xml`, and launches `sysprep /generalize /oobe /shutdown`.
- **Modern Desktop GUI + Full CLI**: Zero external dependencies — runs on stock Python 3 on Windows, with one-click UAC elevation (`Restart as Admin`).

## Quick Start

### Launch the Desktop GUI
Double-click `Launch_ShadowVault.bat` or run:
```powershell
cd C:\Users\user\.gemini\antigravity\scratch\ShadowVault
python -m shadowvault
```
> **Note:** Creating VSS snapshots, reading raw volumes, writing raw restore targets, and registering elevated Task Scheduler jobs require **Administrator privileges**. Click **Restart as Admin** in the top bar of the GUI (or run from an elevated PowerShell).

### CLI Examples
```powershell
# List drives and VSS readiness
python -m shadowvault drives

# Create a hot VSS backup (full, incremental, or differential) with zstd compression
python -m shadowvault backup --source C: --dest D:\Backups --type full --compression zstd-balanced --keep 5 --verify
python -m shadowvault backup --source C: --dest D:\Backups --type incremental --compression zstd-balanced

# Inspect an incremental/differential backup chain
python -m shadowvault chain --image D:\Backups\C_OS_incr_20261209_213000.svimg

# Verify an existing image
python -m shadowvault verify --image D:\Backups\C_Windows_20261208_220500.svimg

# Schedule a daily 2:00 AM hot backup
python -m shadowvault schedule create --name Nightly_C --source C: --dest D:\Backups --frequency DAILY --time 02:00 --keep 5

# Extract to a flat mountable .img file
python -m shadowvault extract --image D:\Backups\C_Windows_20261208_220500.svimg --output E:\Restored\C.img

# Dry-run restore simulation to E:
python -m shadowvault restore --image D:\Backups\C_Windows_20261208_220500.svimg --target E: --dry-run

# Inspect BitLocker status or unlock a locked backup drive
python -m shadowvault bitlocker status
python -m shadowvault bitlocker unlock --drive E: --recovery-key 111111-222222-...

# Inspect WinRE/WinPE boot images and removable USB disks, then build Rescue USB
python -m shadowvault rescue info
python -m shadowvault rescue build-usb --disk 2

# Launch WinPE interactive Rescue Console
python -m shadowvault rescue-shell

# Prepare a restored offline Windows volume for dissimilar hardware
python -m shadowvault hardware-prep --target C: --drivers D:\NewPC_NVMe_Drivers --clear-mounted-devices

# Run Sysprep pre-flight checks or generate unattend.xml for a golden image
python -m shadowvault sysprep check
python -m shadowvault sysprep generate-unattend --output C:\Temp\unattend.xml --skip-oobe

# List physical disks & all partitions (EFI, MSR, OS, Recovery), then image a whole disk
python -m shadowvault disks
python -m shadowvault backup-disk --disk 0 --dest D:\Backups --compression balanced --verify

# Bare-metal restore a .svimg or .svdisk onto a blank replacement disk (preview with --dry-run)
python -m shadowvault bare-metal-restore --image D:\Backups\Disk0_NVMe.svdisk --disk 1 --dry-run
```

## Building a Standalone Windows `.exe`
```powershell
cd C:\Users\user\.gemini\antigravity\scratch\ShadowVault
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```
This produces a single-file, UAC-elevated `dist\ShadowVault.exe` (~12.4 MB) with Python 3.14, `zstd`, and Tkinter bundled — no Python installation required on target PCs.

## Running Tests
```powershell
cd C:\Users\user\.gemini\antigravity\scratch\ShadowVault
python -m unittest discover -s tests -v
```

# ShadowVault — Step-by-Step Help & Recovery Scenarios

Welcome to the **ShadowVault User Guide**. This document walks through every real-world backup, scheduling, BitLocker, Rescue USB, and disaster-recovery scenario step by step.

## Table of Contents
1. [Getting Started & Administrator Privileges](#1-getting-started--administrator-privileges)
2. [Scenario 1: Create Your First Hot VSS Full Backup](#2-scenario-1-create-your-first-hot-vss-full-backup)
3. [Scenario 2: Fast Daily Incremental & Differential Backups](#3-scenario-2-fast-daily-incremental--differential-backups)
4. [Scenario 3: Schedule Automated Backups (Windows Task Scheduler)](#4-scenario-3-schedule-automated-backups-windows-task-scheduler)
5. [Scenario 4: Whole Physical Disk Backup (All Partitions)](#5-scenario-4-whole-physical-disk-backup-all-partitions)
6. [Scenario 5: Build a Bootable WinPE / WinRE Rescue USB](#6-scenario-5-build-a-bootable-winpe--winre-rescue-usb)
7. [Scenario 6: Restore Your Windows OS Drive (C:) from the Rescue USB](#7-scenario-6-restore-your-windows-os-drive-c-from-the-rescue-usb)
8. [Scenario 7: Bare-Metal Recovery onto a Brand-New Blank SSD](#8-scenario-7-bare-metal-recovery-onto-a-brand-new-blank-ssd)
9. [Scenario 8: Restore to Dissimilar Hardware (New Motherboard / New PC)](#9-scenario-8-restore-to-dissimilar-hardware-new-motherboard--new-pc)
10. [Scenario 9: Extract Individual Files Without Overwriting a Disk](#10-scenario-9-extract-individual-files-without-overwriting-a-disk)
11. [BitLocker Reference & Troubleshooting](#11-bitlocker-reference--troubleshooting)

---

## 1. Getting Started & Administrator Privileges

ShadowVault needs **Administrator privileges** to create VSS snapshots, read raw volume sectors, query BitLocker (`manage-bde`), register elevated Task Scheduler jobs, and build Rescue USB drives.

- **Standalone `.exe`**: Double-click `ShadowVault.exe` (prompts UAC automatically).
- **From Source (Python 3.10+, Python 3.14+ recommended for built-in `zstd`)**:
  ```powershell
  python -m shadowvault
  ```
  If the top-right badge says **STANDARD USER**, click **Restart as Admin**.

> **Important Rule**: Always store backups on a **different physical drive** (e.g., internal `D:` SSD or external USB drive) from the drive you are imaging (`C:`).

---

## 2. Scenario 1: Create Your First Hot VSS Full Backup

Use this to back up your running Windows `C:` drive while you continue using your PC.

### GUI Steps
1. Open the **Hot Image (Backup)** tab.
2. Select your source drive (e.g., `C: [OS]`) in the drive table. Verify **VSS** says `Yes`.
3. Click **Browse...** next to **Destination Folder** and pick a folder on another drive (e.g., `D:\Backups`).
4. Choose your options:
   - **Type**: `full`
   - **Compression**: `zstd-balanced` *(recommended — fast 12-thread Zstandard with ~50% size reduction)* or `zstd-fast` *(fastest)*.
   - **Keep N**: Number of newest backups to retain (e.g., `5`, or `0` to keep all).
   - **Verify SHA-256 after backup**: Checked *(recommended for first backup)*.
   - **Exclude pagefile.sys / hiberfil.sys / swapfile.sys**: Checked *(recommended — saves 10–30 GB; Windows recreates them automatically on boot)*.
   - **Exclude large Temp / Recycle Bin files (>=4 MiB)**: Optional extra space savings.
5. Click **Start Hot VSS Backup**.
6. Watch live **Throughput**, **Stored Size**, **Skipped / Unchanged**, **Time Elapsed**, and **ETA**.

### CLI Equivalent
```powershell
python -m shadowvault backup --source C: --dest D:\Backups --type full --compression zstd-balanced --keep 5 --verify
```

**Output files created:**
- `C_OS_full_YYYYMMDD_HHMMSS.svimg` — compressed, checksummed volume image
- `C_OS_full_YYYYMMDD_HHMMSS.svimg.json` — human-readable manifest (SHA-256, BitLocker state, disk GPT layout)
- `C_OS_full_YYYYMMDD_HHMMSS.svimg.idx` — tiny chunk hash index used by future Incremental/Differential backups

---

## 3. Scenario 2: Fast Daily Incremental & Differential Backups

Once you have a **Full** backup in `D:\Backups`, subsequent backups only write **changed 4 MiB blocks** — cutting daily backup time and disk usage dramatically.

- **Incremental**: Stores only blocks changed since the **most recent backup** (Full or Incremental). Fastest and smallest, requires the full chain (`Full -> Inc1 -> Inc2`) to restore.
- **Differential**: Stores only blocks changed since the **most recent Full backup**. Slightly larger, but only requires 2 files (`Full -> Diff`) to restore.

### GUI Steps
1. On **Hot Image (Backup)**, select `C:` and the **same destination folder** (`D:\Backups`) that holds your Full backup.
2. Set **Type** to `incremental` (or `differential`).
3. Click **Start Hot VSS Backup**. *(If no prior Full backup exists, ShadowVault automatically creates a Full base image first.)*

### Inspecting a Backup Chain
- **GUI**: On the **Restore & Verify** tab, browse to any `.svimg` file — ShadowVault automatically displays the full chain (`Full -> Inc1 -> Inc2`) and warns if any parent file is missing.
- **CLI**:
  ```powershell
  python -m shadowvault chain --image D:\Backups\C_OS_incr_20261211_210000.svimg
  ```

> **Chain-Aware Retention**: ShadowVault will never prune a `Full` or `Incremental` parent while a newer kept backup still depends on it.

---

## 4. Scenario 3: Schedule Automated Backups (Windows Task Scheduler)

A popular, reliable schedule is **Weekly Full** (e.g., Sunday 2:00 AM) + **Daily Incremental** (e.g., Daily 3:00 AM).

### GUI Steps
1. Open the **Scheduled Backups** tab.
2. Enter a **Job Name** (e.g., `Daily_C_Incremental`).
3. Select **Source** (`C:`), **Destination** (`D:\Backups`), **Frequency** (`DAILY` / `WEEKLY` / `MONTHLY` / `ONSTART`), **Time** (24-hour `HH:MM`), **Type** (`incremental` or `full`), **Compression** (`zstd-balanced`), and **Keep** count.
4. Click **Save Scheduled Job**.
5. Use **Run Now** to test immediately, **Toggle Enable** to pause, or **Delete Selected** to remove.

### CLI Equivalent
```powershell
python -m shadowvault schedule create --name Daily_C_Incr --source C: --dest D:\Backups --frequency DAILY --time 03:00 --type incremental --compression zstd-balanced --keep 7
```

Scheduled tasks run elevated under `\ShadowVault\<JobName>` in Windows Task Scheduler even when the GUI is closed.

---

## 5. Scenario 4: Whole Physical Disk Backup (All Partitions)

Use this when you want a complete snapshot of **every partition on a physical disk** (EFI System Partition, MSR metadata, `C:` OS via live VSS, secondary partitions, and WinRE Recovery partition) for 1-click bare-metal recovery.

### GUI Steps
1. On **Hot Image (Backup)**, set your **Destination Folder** on a **different physical disk**.
2. Click **Backup Whole Physical Disk (All Partitions)...**.
3. Enter the physical disk number shown in the dialog (e.g., `Disk 1 [OS DISK]`).
4. ShadowVault creates a `.svdisk` bundle folder containing `disk_manifest.json` + each partition's `.svimg`.

### CLI Equivalent
```powershell
python -m shadowvault disks
python -m shadowvault backup-disk --disk 1 --dest D:\Backups --compression zstd-balanced --verify
```

---

## 6. Scenario 5: Build a Bootable WinPE / WinRE Rescue USB (Ventoy Recommended)

Build this **before** an emergency happens! It boots into RAM (`X:\`) and launches the Tkinter-free **ShadowVault Rescue Console** (`ShadowVaultRescue.exe`), so your `C:` drive is offline and unlocked for OS restoration.

### Option A: Ventoy USB (Recommended — Easiest & Most Reliable Across Laptops)
1. Install [Ventoy](https://www.ventoy.net/) onto your USB drive and download Ventoy's `ventoy_wimboot.img` plugin into the `\ventoy\` folder on the USB drive (enables native `.wim` booting).
2. In ShadowVault, open the **Rescue USB (WinPE)** tab and click **Export Rescue .wim (For Ventoy)...**.
3. Save `ShadowVault_Rescue.wim` (leave **Export & inject host NVMe/storage/USB drivers** checked).
4. Copy `ShadowVault_Rescue.wim` (and your `.svimg` backups!) directly onto the Ventoy USB drive and boot from it.

### Option B: Direct Dedicated Rescue USB
1. Open the **Rescue USB (WinPE)** tab and click **Refresh USB & WinRE**.
2. Confirm a base image was detected (built-in **WinRE `winre.wim`** is preferred because it includes **BitLocker `manage-bde`** natively).
3. *(Recommended)* Click **View BitLocker Recovery Key (Before Building)** and save your 48-digit key offline (not on the USB).
4. Select your removable USB drive from **Target USB Disk** *(internal SSDs are automatically hidden for safety)*.
5. Leave **Export & inject host NVMe/storage/USB drivers** checked so the Rescue USB sees your internal NVMe SSD.
6. Click **Build Bootable Rescue USB** and type `DISK <N>` to confirm.
7. Wait for the progress bar to reach `100%` (typically 2–4 minutes).

---

## 7. Scenario 6: Restore Your Windows OS Drive (C:) from the Rescue USB

Use this when Windows won't boot, after a bad update, or after malware/ransomware.

1. Plug in your **ShadowVault Rescue USB** and your **backup drive**.
2. Power on the PC and open the **UEFI/BIOS Boot Menu** (`F12`, `F8`, `F2`, or `Del` depending on manufacturer) and select your USB drive.
3. Wait for WinPE (`X:\`) to boot into **ShadowVault Rescue Shell**.
4. *(If your backup drive is BitLocker-encrypted)* Choose **`[2] Unlock a BitLocker-Encrypted Drive`**, enter the drive letter, and supply your password or 48-digit recovery key.
5. Choose **`[1] List Drives`** to confirm which drive letter is your Windows partition (usually `C:`) and which holds your `.svimg` backup (e.g., `D:` or `E:`).
6. Choose **`[4] Restore a .svimg Backup to an Existing Volume`**:
   - Enter the path to your `.svimg` file (Full, Incremental, or Differential — chains resolve automatically).
   - Enter target drive `C:`.
   - Choose **`Y`** to run **Windows bootloader repair (`bcdboot`)** after restore.
   - Type `C:` to confirm.
7. Once complete, remove the Rescue USB and reboot into Windows.

---

## 8. Scenario 7: Bare-Metal Recovery onto a Brand-New Blank SSD

Use this when your old SSD failed completely and you installed a brand-new unpartitioned SSD.

1. Boot from your **ShadowVault Rescue USB** (see Scenario 6, steps 1–4).
2. Choose **`[5] Bare-Metal Restore to a Blank Physical Disk`** (or in GUI: **Restore & Verify** → **Bare-Metal Restore to Blank Disk...**).
3. Select either:
   - A **whole-disk `.svdisk` bundle** (recreates your exact original GPT/MBR layout including EFI, MSR, OS, and Recovery), **OR**
   - A **single-volume `.svimg`** (ShadowVault automatically provisions a clean 260 MB FAT32 EFI + 16 MB MSR + Primary NTFS GPT layout on the blank SSD).
4. Enter the target blank disk number (use **Dry-Run** first if you want to preview the DiskPart script without touching the disk).
5. Confirm with `DISK <N>`. ShadowVault partitions the SSD, restores all images, and runs `bcdboot` to configure UEFI boot.
6. Remove the Rescue USB and reboot.

---

## 9. Scenario 8: Restore to Dissimilar Hardware (New Motherboard / New PC)

### Option A: Restore Any Regular Hot VSS Backup (Offline Hardware Prep — Recommended)
No Sysprep needed beforehand!
1. Before booting the new PC, download & extract the **new PC's NVMe / SATA / Intel VMD / RAID `.inf` drivers** into a folder on your backup USB (e.g., `E:\NewPC_Drivers`).
2. Boot the new PC from your **ShadowVault Rescue USB** and restore your backup onto `C:` (Scenario 6 or 7).
3. Before rebooting, choose **`[6] Dissimilar Hardware Prep`** in Rescue Shell (or **Dissimilar Hardware Prep...** in GUI):
   - Target drive: `C:`
   - Drivers folder: `E:\NewPC_Drivers` *(or leave blank to rely on Windows' built-in generic NVMe/AHCI drivers)*
   - Clear stale `MountedDevices`: **`Y`** *(recommended on a new disk/controller)*
   - Repair bootloader (`bcdboot`): **`Y`**
4. Reboot into Windows. Plug-and-Play will detect the new motherboard/GPU/NIC; then install the new vendor chipset/GPU drivers.

### Option B: Planned Golden Image Migration (Sysprep)
Use this if you intentionally want a generalized image to deploy onto multiple different PCs:
1. On the source PC, open **Rescue USB (WinPE)** tab → **2. Pre-Image Sysprep Helper**.
2. Click **Run Sysprep Pre-Flight Check** (ensure BitLocker is off/decrypted and `ImageState` is `IMAGE_STATE_COMPLETE`).
3. *(Optional)* Click **Generate unattend.xml...**.
4. Click **Launch Sysprep (`/generalize /shutdown`)** and confirm.
5. After the PC shuts down, boot from your **ShadowVault Rescue USB** and capture the generalized disk before booting Windows again.

---

## 10. Scenario 9: Extract Individual Files Without Overwriting a Disk

To recover specific folders/files from a backup without wiping a drive:
1. Open **Restore & Verify** tab and browse to your `.svimg` (Full, Incremental, or Differential).
2. Select **Extract to flat raw `.img` file (safe, mountable)**.
3. Click **Save As...** and choose an output path (e.g., `D:\Restored\C_backup.img`).
4. Click **Start Restore / Extract**.
5. Open the resulting `.img` file with **7-Zip** or mount it read-only with **OSFMount** to copy out any files you need.

---

## 11. BitLocker Reference & Troubleshooting

### BitLocker Notes
- **During Hot VSS Backup**: An unlocked BitLocker `C:` drive is imaged **decrypted** through VSS, which preserves fast `zstd` compression and zero-block skipping. Store backups on a BitLocker-encrypted destination drive if you want backups encrypted at rest.
- **In WinPE Rescue**: Use option `[2]` (or **Unlock BitLocker Drive...** in GUI) to unlock BitLocker-encrypted backup drives using a password or 48-digit recovery key.
- **After Restoring an OS Volume**: The restored `C:` drive boots decrypted (avoiding TPM PCR recovery loops); you can re-enable BitLocker once back inside Windows.

### Common Issues & Fixes

| Symptom | Cause | Fix |
|---|---|---|
| `VSS Create failed` or `Access Denied` | Not running as Administrator or VSS service disabled | Click **Restart as Admin**; ensure Windows **Volume Shadow Copy** service is set to *Manual* or *Automatic* |
| `0xc000000e` when booting Rescue USB | Built with an older pre-v1.2.1 build before WinPE RAMDisk BCD fix | Rebuild the Rescue USB using v1.2.1+ (**Rescue USB (WinPE)** tab) |
| `INACCESSIBLE_BOOT_DEVICE` on new PC | Storage controller driver mismatch (e.g., Intel VMD vs. AHCI/NVMe) | Boot Rescue USB and run **Dissimilar Hardware Prep** (Scenario 8, Option A) |
| `FSCTL_LOCK_VOLUME failed` during restore | Open files or Explorer windows on the target drive | Close all Explorer windows/apps using the target drive and retry |
| Broken Incremental chain warning | A parent `.svimg` was manually deleted or moved | Keep all `.svimg`, `.svimg.json`, and `.svimg.idx` files from a chain in the same folder |

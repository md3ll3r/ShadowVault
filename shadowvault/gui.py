"""Modern dark-themed Tkinter desktop GUI for ShadowVault."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import List, Optional

from . import __version__
from .bitlocker import BitLockerManager
from .config import (
    HistoryStore,
    format_bytes,
    format_duration,
    get_data_dir,
    is_admin,
    relaunch_as_admin,
)
from .disk_imager import bare_metal_restore, create_whole_disk_image, list_physical_disks
from .drives import DriveInfo, list_drives
from .imager import (
    BACKUP_TYPES,
    COMPRESSION_LEVELS,
    DEFAULT_COMPRESSION,
    ImageCancelledError,
    ImageManifest,
    ImageProgress,
    create_hot_image,
    manifest_path_for,
    resolve_backup_chain,
    verify_image,
)
from .hardware_prep import HardwarePrepManager, SysprepManager
from .rescue import RescueMediaBuilder, USBDriveInfo
from .restore import extract_to_raw_image, restore_to_volume
from .scheduler import (
    ScheduledBackupJob,
    TaskSchedulerManager,
    VALID_DAYS,
    VALID_FREQUENCIES,
)
from .vss import VSSManager
from .winpe import is_winpe, repair_bootloader


logger = logging.getLogger("shadowvault.gui")

# Dark Slate palette
BG_MAIN = "#0F172A"
BG_CARD = "#1E293B"
BG_INPUT = "#0B1220"
FG_TEXT = "#F1F5F9"
FG_MUTED = "#94A3B8"
ACCENT = "#38BDF8"
ACCENT_HOVER = "#0EA5E9"
SUCCESS = "#22C55E"
WARNING = "#F59E0B"
DANGER = "#EF4444"
BORDER = "#334155"


def _enable_high_dpi() -> None:
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


class ShadowVaultApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"ShadowVault v{__version__} — Windows VSS Hot PC Imaging")
        self.geometry("1040x720")
        self.minsize(920, 640)
        self.configure(bg=BG_MAIN)
        self._apply_window_icon()

        self.vss = VSSManager()
        self.bitlocker = BitLockerManager()
        self.hardware_prep = HardwarePrepManager()
        self.sysprep = SysprepManager(bitlocker_manager=self.bitlocker)
        self.rescue_builder = RescueMediaBuilder()
        self.scheduler = TaskSchedulerManager()
        self.history = HistoryStore()
        self.drives: List[DriveInfo] = []
        self.usb_disks: List[USBDriveInfo] = []
        self.in_winpe = is_winpe()

        self._active_cancel: Optional[threading.Event] = None
        self._worker_busy = False

        self._setup_styles()
        self._build_header()
        self._build_tabs()
        # In WinPE Rescue Mode, open directly to Restore & Verify tab
        if self.in_winpe:
            self.notebook.select(self.tab_restore)
        for init_fn in (
            self._refresh_drives,
            self._refresh_schedules,
            self._refresh_rescue_info,
            self._refresh_history,
        ):
            try:
                init_fn()
            except Exception as exc:
                logger.warning("Non-fatal startup refresh error in %s: %s", init_fn.__name__, exc)

    # ------------------------------------------------------------------ Styling
    def _apply_window_icon(self) -> None:
        candidates = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "shadowvault.ico")
        candidates.append(Path(__file__).resolve().parent.parent / "assets" / "shadowvault.ico")
        for ico in candidates:
            if ico.exists():
                try:
                    self.iconbitmap(default=str(ico))
                except Exception:
                    pass
                break

    def _setup_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure(".", background=BG_MAIN, foreground=FG_TEXT, font=("Segoe UI", 10))
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure("Main.TFrame", background=BG_MAIN)
        style.configure("TLabel", background=BG_MAIN, foreground=FG_TEXT)
        style.configure("Card.TLabel", background=BG_CARD, foreground=FG_TEXT)
        style.configure("Muted.TLabel", background=BG_CARD, foreground=FG_MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG_CARD, foreground=FG_TEXT, font=("Segoe UI", 14, "bold"))
        style.configure("Section.TLabel", background=BG_CARD, foreground=ACCENT, font=("Segoe UI", 10, "bold"))

        style.configure("TNotebook", background=BG_MAIN, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=BG_CARD,
            foreground=FG_MUTED,
            padding=(16, 8),
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#273549")],
            foreground=[("selected", ACCENT)],
        )

        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#082F49",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 7),
            borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", ACCENT_HOVER), ("disabled", BORDER)])

        style.configure(
            "Danger.TButton",
            background=DANGER,
            foreground="#FFFFFF",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 7),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", "#DC2626"), ("disabled", BORDER)])

        style.configure(
            "Secondary.TButton",
            background="#334155",
            foreground=FG_TEXT,
            font=("Segoe UI", 9, "bold"),
            padding=(10, 6),
            borderwidth=0,
        )
        style.map("Secondary.TButton", background=[("active", "#475569")])

        style.configure(
            "Treeview",
            background=BG_INPUT,
            foreground=FG_TEXT,
            fieldbackground=BG_INPUT,
            rowheight=26,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background="#1E293B",
            foreground=ACCENT,
            font=("Segoe UI", 9, "bold"),
            borderwidth=0,
        )
        style.map("Treeview", background=[("selected", "#1D4ED8")], foreground=[("selected", "#FFFFFF")])

        style.configure("TEntry", fieldbackground=BG_INPUT, foreground=FG_TEXT, insertcolor=FG_TEXT)
        style.configure("TCombobox", fieldbackground=BG_INPUT, foreground=FG_TEXT)
        style.configure("TCheckbutton", background=BG_CARD, foreground=FG_TEXT)
        style.configure("TRadiobutton", background=BG_CARD, foreground=FG_TEXT)
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT,
            thickness=16,
        )

    # ------------------------------------------------------------------- Header
    def _build_header(self) -> None:
        hdr = ttk.Frame(self, style="Card.TFrame", padding=(16, 12))
        hdr.pack(fill="x", padx=12, pady=(12, 6))

        left = ttk.Frame(hdr, style="Card.TFrame")
        left.pack(side="left", fill="x", expand=True)
        ttk.Label(left, text="ShadowVault", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            left,
            text="Windows Volume Shadow Copy (VSS) Hot Disk Imaging, Scheduling & Restore",
            style="Muted.TLabel",
        ).pack(anchor="w")

        right = ttk.Frame(hdr, style="Card.TFrame")
        right.pack(side="right")

        admin = is_admin()
        badge_bg = "#14532D" if admin else "#78350F"
        badge_fg = "#86EFAC" if admin else "#FDE68A"
        badge_txt = "  ADMINISTRATOR  " if admin else "  STANDARD USER (VSS REQUIRES ADMIN)  "
        tk.Label(
            right,
            text=badge_txt,
            bg=badge_bg,
            fg=badge_fg,
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=4,
        ).pack(side="left", padx=(0, 8))

        if not admin:
            ttk.Button(
                right,
                text="Restart as Admin",
                style="Accent.TButton",
                command=self._on_relaunch_admin,
            ).pack(side="left", padx=(0, 8))

        vss_status = self.vss.get_service_status()
        tk.Label(
            right,
            text=f"  VSS: {vss_status}  ",
            bg="#1E3A5F",
            fg="#BAE6FD",
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=4,
        ).pack(side="left")

        if self.in_winpe:
            tk.Label(
                right,
                text="  WINPE RESCUE MODE  ",
                bg="#4C1D95",
                fg="#DDD6FE",
                font=("Segoe UI", 9, "bold"),
                padx=8,
                pady=4,
            ).pack(side="left", padx=(8, 0))

    def _on_relaunch_admin(self) -> None:
        if relaunch_as_admin(["gui"]):
            self.destroy()
        else:
            messagebox.showwarning("UAC Cancelled", "Administrator elevation was cancelled.")

    # --------------------------------------------------------------------- Tabs
    def _build_tabs(self) -> None:
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=12, pady=(4, 12))

        self.tab_backup = ttk.Frame(self.notebook, style="Main.TFrame", padding=10)
        self.tab_restore = ttk.Frame(self.notebook, style="Main.TFrame", padding=10)
        self.tab_schedule = ttk.Frame(self.notebook, style="Main.TFrame", padding=10)
        self.tab_rescue = ttk.Frame(self.notebook, style="Main.TFrame", padding=10)
        self.tab_shadows = ttk.Frame(self.notebook, style="Main.TFrame", padding=10)
        self.tab_history = ttk.Frame(self.notebook, style="Main.TFrame", padding=10)

        self.notebook.add(self.tab_backup, text="  Hot Image (Backup)  ")
        self.notebook.add(self.tab_restore, text="  Restore & Verify  ")
        self.notebook.add(self.tab_schedule, text="  Scheduled Backups  ")
        self.notebook.add(self.tab_rescue, text="  Rescue USB (WinPE)  ")
        self.notebook.add(self.tab_shadows, text="  VSS Shadows  ")
        self.notebook.add(self.tab_history, text="  History  ")

        self._build_backup_tab()
        self._build_restore_tab()
        self._build_schedule_tab()
        self._build_rescue_tab()
        self._build_shadows_tab()
        self._build_history_tab()

    # ========================================================== TAB 1: BACKUP
    def _build_backup_tab(self) -> None:
        # Source Drives card
        src_card = ttk.Frame(self.tab_backup, style="Card.TFrame", padding=12)
        src_card.pack(fill="x", pady=(0, 10))

        top_row = ttk.Frame(src_card, style="Card.TFrame")
        top_row.pack(fill="x", pady=(0, 6))
        ttk.Label(top_row, text="1. Select Source Drive (Live Hot VSS Snapshot)", style="Section.TLabel").pack(side="left")
        ttk.Button(top_row, text="Refresh Drives", style="Secondary.TButton", command=self._refresh_drives).pack(side="right")
        ttk.Button(top_row, text="Unlock BitLocker...", style="Secondary.TButton", command=self._unlock_bitlocker_dialog).pack(side="right", padx=(0, 6))
        ttk.Button(top_row, text="View Recovery Key", style="Secondary.TButton", command=self._show_recovery_key_dialog).pack(side="right", padx=(0, 6))

        cols = ("drive", "label", "fs", "type", "total", "used", "free", "vss", "bitlocker")
        self.drive_tree = ttk.Treeview(src_card, columns=cols, show="headings", height=5)
        headings = {
            "drive": ("Drive", 75),
            "label": ("Label", 140),
            "fs": ("FS", 60),
            "type": ("Type", 85),
            "total": ("Total", 95),
            "used": ("Used", 95),
            "free": ("Free", 95),
            "vss": ("VSS", 60),
            "bitlocker": ("BitLocker", 115),
        }
        for key, (text, width) in headings.items():
            self.drive_tree.heading(key, text=text)
            self.drive_tree.column(key, width=width, anchor="w")
        self.drive_tree.tag_configure("os_drive", foreground="#7DD3FC")
        self.drive_tree.tag_configure("locked_drive", foreground="#FBBF24")
        self.drive_tree.pack(fill="x")

        # Destination & Options card
        opt_card = ttk.Frame(self.tab_backup, style="Card.TFrame", padding=12)
        opt_card.pack(fill="x", pady=(0, 10))
        ttk.Label(opt_card, text="2. Destination Drive & Imaging Options", style="Section.TLabel").pack(anchor="w", pady=(0, 8))

        dest_row = ttk.Frame(opt_card, style="Card.TFrame")
        dest_row.pack(fill="x", pady=(0, 8))
        ttk.Label(dest_row, text="Destination Folder:", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.bak_dest_var = tk.StringVar()
        ttk.Entry(dest_row, textvariable=self.bak_dest_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(dest_row, text="Browse...", style="Secondary.TButton", command=self._browse_backup_dest).pack(side="left")

        opts_row = ttk.Frame(opt_card, style="Card.TFrame")
        opts_row.pack(fill="x", pady=(0, 8))

        ttk.Label(opts_row, text="Type:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.bak_type_var = tk.StringVar(value="full")
        ttk.Combobox(
            opts_row,
            textvariable=self.bak_type_var,
            values=list(BACKUP_TYPES),
            state="readonly",
            width=12,
        ).pack(side="left", padx=(0, 12))

        ttk.Label(opts_row, text="Compression:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.bak_comp_var = tk.StringVar(value=DEFAULT_COMPRESSION)
        ttk.Combobox(
            opts_row,
            textvariable=self.bak_comp_var,
            values=list(COMPRESSION_LEVELS.keys()),
            state="readonly",
            width=14,
        ).pack(side="left", padx=(0, 12))

        ttk.Label(opts_row, text="Keep N:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.bak_keep_var = tk.IntVar(value=5)
        ttk.Spinbox(opts_row, from_=0, to=100, textvariable=self.bak_keep_var, width=5).pack(side="left", padx=(0, 12))

        self.bak_verify_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts_row, text="Verify SHA-256 after backup", variable=self.bak_verify_var).pack(side="left")

        excl_row = ttk.Frame(opt_card, style="Card.TFrame")
        excl_row.pack(fill="x", pady=(0, 8))
        self.bak_excl_pagefile_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            excl_row, text="Exclude pagefile.sys / hiberfil.sys / swapfile.sys (Recommended)",
            variable=self.bak_excl_pagefile_var
        ).pack(side="left", padx=(0, 18))
        self.bak_excl_temp_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            excl_row, text="Exclude large Temp / Recycle Bin files (>=4 MiB)",
            variable=self.bak_excl_temp_var
        ).pack(side="left")

        btn_row = ttk.Frame(opt_card, style="Card.TFrame")
        btn_row.pack(fill="x", pady=(4, 0))
        self.btn_start_bak = ttk.Button(
            btn_row, text="Start Hot VSS Backup", style="Accent.TButton", command=self._start_backup
        )
        self.btn_start_bak.pack(side="left", padx=(0, 8))
        ttk.Button(
            btn_row, text="Backup Whole Physical Disk (All Partitions)...", style="Secondary.TButton",
            command=self._start_whole_disk_backup_dialog
        ).pack(side="left", padx=(0, 8))
        self.btn_cancel_bak = ttk.Button(
            btn_row, text="Cancel", style="Danger.TButton", command=self._cancel_active, state="disabled"
        )
        self.btn_cancel_bak.pack(side="left")

        # Progress & Live Telemetry Cards
        prog_card = ttk.Frame(self.tab_backup, style="Card.TFrame", padding=12)
        prog_card.pack(fill="both", expand=True)

        telemetry_row = ttk.Frame(prog_card, style="Card.TFrame")
        telemetry_row.pack(fill="x", pady=(0, 8))
        self.stat_speed_var = tk.StringVar(value="0.0 MiB/s")
        self.stat_written_var = tk.StringVar(value="0 B")
        self.stat_skipped_var = tk.StringVar(value="0 B")
        self.stat_elapsed_var = tk.StringVar(value="00:00")
        self.stat_eta_var = tk.StringVar(value="--:--")
        for title, var in [
            ("THROUGHPUT", self.stat_speed_var),
            ("STORED SIZE", self.stat_written_var),
            ("SKIPPED / UNCHANGED", self.stat_skipped_var),
            ("TIME ELAPSED", self.stat_elapsed_var),
            ("ETA", self.stat_eta_var),
        ]:
            tile = tk.Frame(telemetry_row, bg=BG_INPUT, padx=10, pady=6, highlightthickness=1, highlightbackground=BORDER)
            tile.pack(side="left", fill="x", expand=True, padx=(0, 6))
            tk.Label(tile, text=title, bg=BG_INPUT, fg=FG_MUTED, font=("Segoe UI", 8, "bold")).pack(anchor="w")
            tk.Label(tile, textvariable=var, bg=BG_INPUT, fg=ACCENT, font=("Segoe UI", 11, "bold")).pack(anchor="w")

        self.bak_status_var = tk.StringVar(value="Ready. Select a source drive and destination folder on another drive.")
        ttk.Label(prog_card, textvariable=self.bak_status_var, style="Card.TLabel").pack(anchor="w", pady=(0, 6))

        self.bak_progress = ttk.Progressbar(prog_card, mode="determinate", maximum=100)
        self.bak_progress.pack(fill="x", pady=(0, 8))

        self.bak_log = tk.Text(
            prog_card, height=8, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT,
            relief="flat", font=("Consolas", 9), state="disabled"
        )
        self.bak_log.pack(fill="both", expand=True)

    def _browse_backup_dest(self) -> None:
        chosen = filedialog.askdirectory(title="Select Backup Destination Folder (Different Drive)")
        if chosen:
            self.bak_dest_var.set(chosen)

    def _log_backup(self, msg: str) -> None:
        self._append_log(self.bak_log, msg)

    def _start_backup(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another imaging or restore operation is already running.")
            return
        sel = self.drive_tree.selection()
        if not sel:
            messagebox.showwarning("No Source Selected", "Please select a source drive from the table.")
            return
        source_drive = self.drive_tree.item(sel[0], "values")[0].replace(" [OS]", "").strip()
        dest_dir = self.bak_dest_var.get().strip()
        if not dest_dir:
            messagebox.showwarning("No Destination", "Please choose a destination folder on another drive.")
            return

        comp = self.bak_comp_var.get()
        btype = self.bak_type_var.get()
        keep = int(self.bak_keep_var.get())
        verify_after = bool(self.bak_verify_var.get())
        excl_pagefile = bool(self.bak_excl_pagefile_var.get())
        excl_temp = bool(self.bak_excl_temp_var.get())

        self._worker_busy = True
        self._active_cancel = threading.Event()
        self.btn_start_bak.config(state="disabled")
        self.btn_cancel_bak.config(state="normal")
        self.bak_progress["value"] = 0
        self.stat_speed_var.set("0.0 MiB/s")
        self.stat_written_var.set("0 B")
        self.stat_skipped_var.set("0 B")
        self.stat_elapsed_var.set("00:00")
        self.stat_eta_var.set("--:--")
        self._log_backup(
            f"Starting {btype.upper()} hot VSS backup: {source_drive} -> {dest_dir} "
            f"(compression={comp}, keep={keep}, exclude_pagefile={excl_pagefile}, exclude_temp={excl_temp})"
        )

        def _worker():
            try:
                manifest = create_hot_image(
                    source_drive,
                    Path(dest_dir),
                    compression=comp,
                    backup_type=btype,
                    exclude_pagefile=excl_pagefile,
                    exclude_temp=excl_temp,
                    keep_count=keep,
                    verify_after=verify_after,
                    cancel_event=self._active_cancel,
                    progress_cb=lambda p: self.after(0, self._on_backup_progress, p),
                    vss_manager=self.vss,
                    history_store=self.history,
                )
                self.after(0, self._on_backup_done, manifest, dest_dir)
            except ImageCancelledError:
                self.after(0, self._on_backup_error, "Backup cancelled by user.")
            except Exception as exc:
                self.after(0, self._on_backup_error, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_backup_progress(self, p: ImageProgress) -> None:
        self.bak_progress["value"] = p.percent
        speed_mb = p.throughput_bps / (1024 * 1024)
        self.stat_speed_var.set(f"{speed_mb:.1f} MiB/s")
        self.stat_written_var.set(format_bytes(p.bytes_written))
        self.stat_skipped_var.set(format_bytes(p.zero_bytes_skipped))
        self.stat_elapsed_var.set(format_duration(p.elapsed_seconds))
        self.stat_eta_var.set(format_duration(p.eta_seconds))
        extra = f" | {p.message}" if p.message else ""
        self.bak_status_var.set(
            f"{p.phase}: {p.percent:.1f}% | "
            f"{format_bytes(p.bytes_processed)} / {format_bytes(p.total_bytes)}{extra}"
        )

    def _on_backup_done(self, manifest: ImageManifest, dest_dir: str) -> None:
        self._worker_busy = False
        self.btn_start_bak.config(state="normal")
        self.btn_cancel_bak.config(state="disabled")
        self.bak_progress["value"] = 100
        self.stat_elapsed_var.set(format_duration(manifest.duration_seconds))
        self.stat_eta_var.set("00:00")
        summary = (
            f"Backup complete: {Path(dest_dir) / manifest.image_file}\n"
            f"Raw: {format_bytes(manifest.raw_size_bytes)} -> Stored: {format_bytes(manifest.stored_size_bytes)} "
            f"({manifest.compression_ratio:.1%}) in {format_duration(manifest.duration_seconds)}\n"
            f"SHA-256: {manifest.sha256}"
        )
        self.bak_status_var.set("Backup completed successfully.")
        self._log_backup(summary)
        self._refresh_history()
        messagebox.showinfo("Backup Complete", summary)

    def _on_backup_error(self, err: str) -> None:
        self._worker_busy = False
        self.btn_start_bak.config(state="normal")
        self.btn_cancel_bak.config(state="disabled")
        self.bak_status_var.set(f"Error: {err}")
        self._log_backup(f"ERROR: {err}")
        self._refresh_history()
        messagebox.showerror("Backup Failed", err)

    # ========================================================== TAB 2: RESTORE
    def _build_restore_tab(self) -> None:
        img_card = ttk.Frame(self.tab_restore, style="Card.TFrame", padding=12)
        img_card.pack(fill="x", pady=(0, 10))
        ttk.Label(img_card, text="1. Select ShadowVault Image (.svimg)", style="Section.TLabel").pack(anchor="w", pady=(0, 6))

        row = ttk.Frame(img_card, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 8))
        self.res_image_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.res_image_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(row, text="Browse .svimg...", style="Secondary.TButton", command=self._browse_restore_image).pack(side="left", padx=(0, 6))
        ttk.Button(row, text="Verify Integrity", style="Secondary.TButton", command=self._start_verify).pack(side="left")

        self.res_manifest_var = tk.StringVar(value="No image selected.")
        ttk.Label(img_card, textvariable=self.res_manifest_var, style="Muted.TLabel", justify="left").pack(anchor="w")

        # Restore target card
        tgt_card = ttk.Frame(self.tab_restore, style="Card.TFrame", padding=12)
        tgt_card.pack(fill="x", pady=(0, 10))
        ttk.Label(tgt_card, text="2. Restore Target & Mode", style="Section.TLabel").pack(anchor="w", pady=(0, 8))

        self.res_mode_var = tk.StringVar(value="volume")
        mode_row = ttk.Frame(tgt_card, style="Card.TFrame")
        mode_row.pack(fill="x", pady=(0, 8))
        ttk.Radiobutton(
            mode_row, text="Restore directly to target volume (locks & overwrites target drive)",
            variable=self.res_mode_var, value="volume"
        ).pack(side="left", padx=(0, 16))
        ttk.Radiobutton(
            mode_row, text="Extract to flat raw .img file (safe, mountable)",
            variable=self.res_mode_var, value="extract"
        ).pack(side="left")

        vol_row = ttk.Frame(tgt_card, style="Card.TFrame")
        vol_row.pack(fill="x", pady=(0, 6))
        target_lbl = "Target Volume (WinPE Offline Allowed):" if self.in_winpe else "Target Volume (Non-OS):"
        ttk.Label(vol_row, text=target_lbl, style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.res_target_var = tk.StringVar()
        self.res_target_combo = ttk.Combobox(vol_row, textvariable=self.res_target_var, state="readonly", width=32)
        self.res_target_combo.pack(side="left", padx=(0, 14))

        self.res_dryrun_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(vol_row, text="Dry-Run Simulation", variable=self.res_dryrun_var).pack(side="left", padx=(0, 12))

        self.res_boot_repair_var = tk.BooleanVar(value=self.in_winpe)
        ttk.Checkbutton(vol_row, text="Repair Windows Bootloader (bcdboot)", variable=self.res_boot_repair_var).pack(side="left")

        ext_row = ttk.Frame(tgt_card, style="Card.TFrame")
        ext_row.pack(fill="x", pady=(0, 8))
        ttk.Label(ext_row, text="Extract .img Output Path:", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.res_extract_var = tk.StringVar()
        ttk.Entry(ext_row, textvariable=self.res_extract_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(ext_row, text="Save As...", style="Secondary.TButton", command=self._browse_extract_out).pack(side="left")

        btn_row = ttk.Frame(tgt_card, style="Card.TFrame")
        btn_row.pack(fill="x")
        self.btn_start_res = ttk.Button(btn_row, text="Start Restore / Extract", style="Accent.TButton", command=self._start_restore)
        self.btn_start_res.pack(side="left", padx=(0, 8))
        self.btn_cancel_res = ttk.Button(btn_row, text="Cancel", style="Danger.TButton", command=self._cancel_active, state="disabled")
        self.btn_cancel_res.pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="Bare-Metal Restore to Blank Disk...", style="Secondary.TButton", command=self._bare_metal_restore_dialog).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="Dissimilar Hardware Prep...", style="Secondary.TButton", command=self._run_hardware_prep_dialog).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="Unlock BitLocker Drive...", style="Secondary.TButton", command=self._unlock_bitlocker_dialog).pack(side="right")

        # Progress card with live telemetry
        prog_card = ttk.Frame(self.tab_restore, style="Card.TFrame", padding=12)
        prog_card.pack(fill="both", expand=True)

        res_tel = ttk.Frame(prog_card, style="Card.TFrame")
        res_tel.pack(fill="x", pady=(0, 8))
        self.res_speed_var = tk.StringVar(value="0.0 MiB/s")
        self.res_done_var = tk.StringVar(value="0 B")
        self.res_elapsed_var = tk.StringVar(value="00:00")
        self.res_eta_var = tk.StringVar(value="--:--")
        for title, var in [
            ("THROUGHPUT", self.res_speed_var),
            ("PROCESSED", self.res_done_var),
            ("TIME ELAPSED", self.res_elapsed_var),
            ("ETA", self.res_eta_var),
        ]:
            tile = tk.Frame(res_tel, bg=BG_INPUT, padx=10, pady=6, highlightthickness=1, highlightbackground=BORDER)
            tile.pack(side="left", fill="x", expand=True, padx=(0, 6))
            tk.Label(tile, text=title, bg=BG_INPUT, fg=FG_MUTED, font=("Segoe UI", 8, "bold")).pack(anchor="w")
            tk.Label(tile, textvariable=var, bg=BG_INPUT, fg=ACCENT, font=("Segoe UI", 11, "bold")).pack(anchor="w")

        self.res_status_var = tk.StringVar(value="Select an image to inspect, verify, or restore.")
        ttk.Label(prog_card, textvariable=self.res_status_var, style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        self.res_progress = ttk.Progressbar(prog_card, mode="determinate", maximum=100)
        self.res_progress.pack(fill="x", pady=(0, 8))
        self.res_log = tk.Text(
            prog_card, height=8, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT,
            relief="flat", font=("Consolas", 9), state="disabled"
        )
        self.res_log.pack(fill="both", expand=True)

    def _browse_restore_image(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select ShadowVault Image",
            filetypes=[("ShadowVault Images", "*.svimg"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        self.res_image_var.set(chosen)
        p = Path(chosen)
        mpath = manifest_path_for(p)
        if mpath.exists():
            try:
                m = ImageManifest.from_file(p)
                try:
                    chain = resolve_backup_chain(p)
                    chain_str = " -> ".join(c.name for c in chain)
                    chain_note = f"Chain ({len(chain)} image{'s' if len(chain) != 1 else ''}, OK): {chain_str}"
                except Exception as c_exc:
                    chain_note = f"WARNING — Broken Chain: {c_exc}"
                self.res_manifest_var.set(
                    f"[{m.backup_type.upper()}] Source: {m.source_drive} ({m.source_label or 'Local Disk'}, {m.source_filesystem}, BitLocker: {m.source_bitlocker_status}) on {m.hostname}  |  Created: {m.created_at}\n"
                    f"Raw: {format_bytes(m.raw_size_bytes)}  |  Stored: {format_bytes(m.stored_size_bytes)} "
                    f"({m.compression_ratio:.1%}, {m.compression})  |  Unchanged: {m.unchanged_chunks}/{m.chunk_count} chunks  |  SHA-256: {m.sha256[:20]}...\n"
                    f"{chain_note}"
                )
            except Exception as exc:
                self.res_manifest_var.set(f"Could not read manifest: {exc}")
        else:
            self.res_manifest_var.set("Warning: Companion .svimg.json manifest not found.")

    def _browse_extract_out(self) -> None:
        chosen = filedialog.asksaveasfilename(
            title="Save Extracted Raw Disk Image",
            defaultextension=".img",
            filetypes=[("Raw Disk Image", "*.img"), ("All Files", "*.*")],
        )
        if chosen:
            self.res_extract_var.set(chosen)

    def _start_verify(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is already running.")
            return
        img = self.res_image_var.get().strip()
        if not img:
            messagebox.showwarning("No Image", "Select a .svimg file first.")
            return

        self._worker_busy = True
        self._active_cancel = threading.Event()
        self.btn_start_res.config(state="disabled")
        self.btn_cancel_res.config(state="normal")
        self.res_progress["value"] = 0
        self._append_log(self.res_log, f"Verifying image integrity: {img}")

        def _worker():
            try:
                _, msg, _ = verify_image(
                    Path(img),
                    cancel_event=self._active_cancel,
                    progress_cb=lambda p: self.after(0, self._on_restore_progress, p),
                )
                self.after(0, self._on_restore_done, f"Verification PASSED: {msg}")
            except Exception as exc:
                self.after(0, self._on_restore_error, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _start_restore(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is already running.")
            return
        img = self.res_image_var.get().strip()
        if not img:
            messagebox.showwarning("No Image", "Please select a .svimg file.")
            return
        mode = self.res_mode_var.get()

        if mode == "extract":
            out_path = self.res_extract_var.get().strip()
            if not out_path:
                messagebox.showwarning("No Output Path", "Choose a destination path for the extracted .img file.")
                return
            self._run_restore_worker(
                lambda: extract_to_raw_image(
                    Path(img),
                    Path(out_path),
                    cancel_event=self._active_cancel,
                    progress_cb=lambda p: self.after(0, self._on_restore_progress, p),
                    history_store=self.history,
                ),
                f"Extracting {img} -> {out_path}",
            )
            return

        target_disp = self.res_target_var.get().strip()
        if not target_disp:
            messagebox.showwarning("No Target Drive", "Select a non-OS target volume.")
            return
        target_letter = target_disp.split()[0]
        dry_run = bool(self.res_dryrun_var.get())

        if not dry_run:
            typed = simpledialog.askstring(
                "Confirm Destructive Restore",
                f"WARNING: ALL DATA ON {target_letter} WILL BE PERMANENTLY OVERWRITTEN!\n\n"
                f"Type {target_letter} to confirm:",
                parent=self,
            )
            if not typed or typed.strip().upper() != target_letter.upper():
                messagebox.showinfo("Cancelled", "Restore cancelled (confirmation did not match).")
                return

        self._run_restore_worker(
            lambda: restore_to_volume(
                Path(img),
                target_letter,
                verify_first=True,
                dry_run=dry_run,
                repair_boot=bool(self.res_boot_repair_var.get()) and not dry_run,
                cancel_event=self._active_cancel,
                progress_cb=lambda p: self.after(0, self._on_restore_progress, p),
                history_store=self.history,
            ),
            f"Restoring {img} -> {target_letter} (dry_run={dry_run}, repair_boot={self.res_boot_repair_var.get()})",
        )

    def _run_restore_worker(self, fn, start_msg: str) -> None:
        self._worker_busy = True
        self._active_cancel = threading.Event()
        self.btn_start_res.config(state="disabled")
        self.btn_cancel_res.config(state="normal")
        self.res_progress["value"] = 0
        self.res_speed_var.set("0.0 MiB/s")
        self.res_done_var.set("0 B")
        self.res_elapsed_var.set("00:00")
        self.res_eta_var.set("--:--")
        self._append_log(self.res_log, start_msg)

        def _worker():
            try:
                res = fn()
                msg = (
                    f"Operation ({res.mode}) succeeded: {format_bytes(res.bytes_written)} "
                    f"to {res.target} in {format_duration(res.duration_seconds)} | SHA-256: {res.sha256[:20]}..."
                )
                self.after(0, self._on_restore_done, msg)
            except Exception as exc:
                self.after(0, self._on_restore_error, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_restore_progress(self, p: ImageProgress) -> None:
        self.res_progress["value"] = p.percent
        speed_mb = p.throughput_bps / (1024 * 1024)
        self.res_speed_var.set(f"{speed_mb:.1f} MiB/s")
        self.res_done_var.set(format_bytes(p.bytes_processed))
        self.res_elapsed_var.set(format_duration(p.elapsed_seconds))
        self.res_eta_var.set(format_duration(p.eta_seconds))
        self.res_status_var.set(
            f"{p.phase}: {p.percent:.1f}% | {format_bytes(p.bytes_processed)} / {format_bytes(p.total_bytes)} | "
            f"Elapsed {format_duration(p.elapsed_seconds)} | ETA {format_duration(p.eta_seconds)}"
        )

    def _on_restore_done(self, msg: str) -> None:
        self._worker_busy = False
        self.btn_start_res.config(state="normal")
        self.btn_cancel_res.config(state="disabled")
        self.res_progress["value"] = 100
        self.res_eta_var.set("00:00")
        self.res_status_var.set(msg)
        self._append_log(self.res_log, msg)
        self._refresh_history()
        messagebox.showinfo("Success", msg)

    def _on_restore_error(self, err: str) -> None:
        self._worker_busy = False
        self.btn_start_res.config(state="normal")
        self.btn_cancel_res.config(state="disabled")
        self.res_status_var.set(f"Error: {err}")
        self._append_log(self.res_log, f"ERROR: {err}")
        self._refresh_history()
        messagebox.showerror("Restore Error", err)

    # ======================================================== TAB 3: SCHEDULES
    def _build_schedule_tab(self) -> None:
        form = ttk.Frame(self.tab_schedule, style="Card.TFrame", padding=12)
        form.pack(fill="x", pady=(0, 10))
        ttk.Label(form, text="Create / Update Scheduled VSS Backup (Windows Task Scheduler)", style="Section.TLabel").pack(anchor="w", pady=(0, 8))

        r1 = ttk.Frame(form, style="Card.TFrame")
        r1.pack(fill="x", pady=(0, 6))
        ttk.Label(r1, text="Job Name:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_name_var = tk.StringVar(value="Nightly_OS_Backup")
        ttk.Entry(r1, textvariable=self.sch_name_var, width=22).pack(side="left", padx=(0, 12))

        ttk.Label(r1, text="Source:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_src_var = tk.StringVar(value="C:")
        self.sch_src_combo = ttk.Combobox(r1, textvariable=self.sch_src_var, state="readonly", width=18)
        self.sch_src_combo.pack(side="left", padx=(0, 12))

        ttk.Label(r1, text="Destination:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_dest_var = tk.StringVar()
        ttk.Entry(r1, textvariable=self.sch_dest_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(r1, text="Browse...", style="Secondary.TButton", command=self._browse_sch_dest).pack(side="left")

        r2 = ttk.Frame(form, style="Card.TFrame")
        r2.pack(fill="x", pady=(0, 8))
        ttk.Label(r2, text="Frequency:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_freq_var = tk.StringVar(value="DAILY")
        ttk.Combobox(r2, textvariable=self.sch_freq_var, values=list(VALID_FREQUENCIES), state="readonly", width=11).pack(side="left", padx=(0, 10))

        ttk.Label(r2, text="Time (HH:MM):", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_time_var = tk.StringVar(value="02:00")
        ttk.Entry(r2, textvariable=self.sch_time_var, width=8).pack(side="left", padx=(0, 10))

        ttk.Label(r2, text="Day (Weekly):", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_day_var = tk.StringVar(value="SUN")
        ttk.Combobox(r2, textvariable=self.sch_day_var, values=list(VALID_DAYS), state="readonly", width=7).pack(side="left", padx=(0, 10))

        ttk.Label(r2, text="Type:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        self.sch_type_var = tk.StringVar(value="incremental")
        ttk.Combobox(r2, textvariable=self.sch_type_var, values=list(BACKUP_TYPES), state="readonly", width=11).pack(side="left", padx=(0, 8))

        ttk.Label(r2, text="Compression:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        self.sch_comp_var = tk.StringVar(value=DEFAULT_COMPRESSION)
        ttk.Combobox(r2, textvariable=self.sch_comp_var, values=list(COMPRESSION_LEVELS.keys()), state="readonly", width=12).pack(side="left", padx=(0, 8))

        ttk.Label(r2, text="Keep:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        self.sch_keep_var = tk.IntVar(value=5)
        ttk.Spinbox(r2, from_=0, to=100, textvariable=self.sch_keep_var, width=5).pack(side="left")

        r3 = ttk.Frame(form, style="Card.TFrame")
        r3.pack(fill="x")
        ttk.Button(r3, text="Save Scheduled Job", style="Accent.TButton", command=self._save_schedule).pack(side="left", padx=(0, 8))
        ttk.Button(r3, text="Run Now", style="Secondary.TButton", command=self._run_schedule).pack(side="left", padx=(0, 8))
        ttk.Button(r3, text="Toggle Enable", style="Secondary.TButton", command=self._toggle_schedule).pack(side="left", padx=(0, 8))
        ttk.Button(r3, text="Delete Selected", style="Danger.TButton", command=self._delete_schedule).pack(side="left", padx=(0, 8))
        ttk.Button(r3, text="Refresh", style="Secondary.TButton", command=self._refresh_schedules).pack(side="right")

        list_card = ttk.Frame(self.tab_schedule, style="Card.TFrame", padding=12)
        list_card.pack(fill="both", expand=True)
        cols = ("name", "source", "dest", "schedule", "keep", "status", "next_run")
        self.sch_tree = ttk.Treeview(list_card, columns=cols, show="headings")
        for key, title, w in [
            ("name", "Job Name", 150),
            ("source", "Source", 65),
            ("dest", "Destination", 210),
            ("schedule", "Schedule", 125),
            ("keep", "Keep", 55),
            ("status", "Task Status", 100),
            ("next_run", "Next Run", 160),
        ]:
            self.sch_tree.heading(key, text=title)
            self.sch_tree.column(key, width=w, anchor="w")
        self.sch_tree.pack(fill="both", expand=True)

    def _browse_sch_dest(self) -> None:
        chosen = filedialog.askdirectory(title="Select Scheduled Backup Destination")
        if chosen:
            self.sch_dest_var.set(chosen)

    def _save_schedule(self) -> None:
        try:
            src_raw = self.sch_src_var.get().split()[0]
            dest = self.sch_dest_var.get().strip()
            if not dest:
                raise ValueError("Please choose a destination directory.")
            job = ScheduledBackupJob(
                name=self.sch_name_var.get(),
                source_drive=src_raw,
                dest_dir=dest,
                frequency=self.sch_freq_var.get(),
                start_time=self.sch_time_var.get(),
                day_of_week=self.sch_day_var.get(),
                compression=self.sch_comp_var.get(),
                backup_type=self.sch_type_var.get(),
                keep_count=int(self.sch_keep_var.get()),
            )
            self.scheduler.create_job(job)
            self._refresh_schedules()
            messagebox.showinfo("Scheduled", f"Registered Windows Scheduled Task '{job.task_name}'.")
        except Exception as exc:
            messagebox.showerror("Schedule Error", str(exc))

    def _selected_schedule_name(self) -> Optional[str]:
        sel = self.sch_tree.selection()
        if not sel:
            messagebox.showwarning("No Selection", "Select a scheduled job first.")
            return None
        return str(self.sch_tree.item(sel[0], "values")[0])

    def _run_schedule(self) -> None:
        name = self._selected_schedule_name()
        if not name:
            return
        try:
            self.scheduler.run_now(name)
            messagebox.showinfo("Triggered", f"Triggered scheduled job '{name}'.")
        except Exception as exc:
            messagebox.showerror("Run Error", str(exc))

    def _toggle_schedule(self) -> None:
        name = self._selected_schedule_name()
        if not name:
            return
        try:
            jobs = {j.name: j for j in self.scheduler.list_jobs()}
            if name in jobs:
                self.scheduler.set_enabled(name, not jobs[name].enabled)
                self._refresh_schedules()
        except Exception as exc:
            messagebox.showerror("Toggle Error", str(exc))

    def _delete_schedule(self) -> None:
        name = self._selected_schedule_name()
        if not name:
            return
        if not messagebox.askyesno("Confirm Delete", f"Delete scheduled backup job '{name}'?"):
            return
        try:
            self.scheduler.delete_job(name)
            self._refresh_schedules()
        except Exception as exc:
            messagebox.showerror("Delete Error", str(exc))

    def _refresh_schedules(self) -> None:
        for item in self.sch_tree.get_children():
            self.sch_tree.delete(item)
        for job in self.scheduler.list_jobs():
            st = self.scheduler.query_task_status(job.name)
            sched_str = f"{job.frequency} {job.start_time}" if job.frequency != "ONSTART" else "ONSTART"
            if job.frequency == "WEEKLY":
                sched_str = f"WEEKLY {job.day_of_week} {job.start_time}"
            self.sch_tree.insert(
                "",
                "end",
                values=(
                    job.name,
                    job.source_drive,
                    job.dest_dir,
                    sched_str,
                    job.keep_count,
                    st.get("Status", "Enabled" if job.enabled else "Disabled"),
                    st.get("Next Run Time", "N/A"),
                ),
            )

    # ======================================================== TAB 4: RESCUE USB
    def _build_rescue_tab(self) -> None:
        info_card = ttk.Frame(self.tab_rescue, style="Card.TFrame", padding=12)
        info_card.pack(fill="x", pady=(0, 10))

        top = ttk.Frame(info_card, style="Card.TFrame")
        top.pack(fill="x", pady=(0, 6))
        ttk.Label(top, text="Bootable WinRE / WinPE Rescue USB Builder (BitLocker-Aware)", style="Section.TLabel").pack(side="left")
        ttk.Button(top, text="Refresh USB & WinRE", style="Secondary.TButton", command=self._refresh_rescue_info).pack(side="right")

        self.rescue_source_var = tk.StringVar(value="Scanning for WinRE (winre.wim) / Windows ADK...")
        ttk.Label(info_card, textvariable=self.rescue_source_var, style="Muted.TLabel", justify="left").pack(anchor="w")

        usb_card = ttk.Frame(self.tab_rescue, style="Card.TFrame", padding=12)
        usb_card.pack(fill="x", pady=(0, 10))
        ttk.Label(usb_card, text="1. Select Removable USB Drive (Internal SSDs are hidden for safety)", style="Section.TLabel").pack(anchor="w", pady=(0, 6))

        r1 = ttk.Frame(usb_card, style="Card.TFrame")
        r1.pack(fill="x", pady=(0, 8))
        ttk.Label(r1, text="Target USB Disk:", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.rescue_usb_var = tk.StringVar()
        self.rescue_usb_combo = ttk.Combobox(r1, textvariable=self.rescue_usb_var, state="readonly", width=55)
        self.rescue_usb_combo.pack(side="left", fill="x", expand=True)

        r2 = ttk.Frame(usb_card, style="Card.TFrame")
        r2.pack(fill="x", pady=(0, 8))
        ttk.Label(r2, text="Portable Python Dir (Optional):", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.rescue_py_var = tk.StringVar()
        ttk.Entry(r2, textvariable=self.rescue_py_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(r2, text="Browse...", style="Secondary.TButton", command=self._browse_rescue_python).pack(side="left")

        r3 = ttk.Frame(usb_card, style="Card.TFrame")
        r3.pack(fill="x", pady=(0, 8))
        self.rescue_drivers_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            r3, text="Export & inject host NVMe/storage/USB drivers into Rescue boot.wim",
            variable=self.rescue_drivers_var
        ).pack(side="left")

        btn_row = ttk.Frame(usb_card, style="Card.TFrame")
        btn_row.pack(fill="x")
        self.btn_build_wim = ttk.Button(
            btn_row, text="Export Rescue .wim (For Ventoy)...", style="Accent.TButton", command=self._start_build_ventoy_wim
        )
        self.btn_build_wim.pack(side="left", padx=(0, 8))
        self.btn_build_usb = ttk.Button(
            btn_row, text="Build Bootable Rescue USB", style="Secondary.TButton", command=self._start_build_rescue_usb
        )
        self.btn_build_usb.pack(side="left", padx=(0, 8))
        ttk.Button(
            btn_row, text="View BitLocker Recovery Key (Before Building)", style="Secondary.TButton",
            command=self._show_recovery_key_dialog
        ).pack(side="left")

        # Pre-Image Sysprep Golden-Image Helper card
        sp_card = ttk.Frame(self.tab_rescue, style="Card.TFrame", padding=12)
        sp_card.pack(fill="x", pady=(0, 10))
        ttk.Label(sp_card, text="2. Pre-Image Sysprep Helper (Optional — For Generalized Golden Images)", style="Section.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Label(
            sp_card,
            text="Run Sysprep /generalize /oobe /shutdown before capturing from Rescue USB if migrating to multiple different PCs.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 8))
        sp_btns = ttk.Frame(sp_card, style="Card.TFrame")
        sp_btns.pack(fill="x")
        ttk.Button(sp_btns, text="Run Sysprep Pre-Flight Check", style="Secondary.TButton", command=self._sysprep_preflight_dialog).pack(side="left", padx=(0, 8))
        ttk.Button(sp_btns, text="Generate unattend.xml...", style="Secondary.TButton", command=self._sysprep_generate_unattend_dialog).pack(side="left", padx=(0, 8))
        ttk.Button(sp_btns, text="Launch Sysprep (/generalize /shutdown)", style="Danger.TButton", command=self._sysprep_launch_dialog).pack(side="left")

        log_card = ttk.Frame(self.tab_rescue, style="Card.TFrame", padding=12)
        log_card.pack(fill="both", expand=True)

        status_row = ttk.Frame(log_card, style="Card.TFrame")
        status_row.pack(fill="x", pady=(0, 6))
        self.rescue_status_var = tk.StringVar(value="Ready to build bootable Rescue USB.")
        ttk.Label(status_row, textvariable=self.rescue_status_var, style="Card.TLabel").pack(side="left")
        self.rescue_elapsed_var = tk.StringVar(value="Elapsed: 00:00")
        ttk.Label(status_row, textvariable=self.rescue_elapsed_var, style="Section.TLabel").pack(side="right")

        self.rescue_progress = ttk.Progressbar(log_card, mode="determinate", maximum=100)
        self.rescue_progress.pack(fill="x", pady=(0, 8))

        self.rescue_log = tk.Text(
            log_card, height=8, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT,
            relief="flat", font=("Consolas", 9), state="disabled"
        )
        self.rescue_log.pack(fill="both", expand=True)

    def _browse_rescue_python(self) -> None:
        chosen = filedialog.askdirectory(title="Select Portable / Embeddable Python Folder")
        if chosen:
            self.rescue_py_var.set(chosen)

    def _refresh_rescue_info(self) -> None:
        sources = self.rescue_builder.find_boot_image_sources()
        if sources:
            s = sources[0]
            bl_txt = "Native BitLocker (manage-bde) included" if s.bitlocker_native else "ADK WinPE"
            self.rescue_source_var.set(f"Base Boot Image: [{s.kind}] {s.path}\n{bl_txt} — {s.notes}")
        else:
            self.rescue_source_var.set(
                "No WinRE/WinPE image detected yet. Restart ShadowVault as Administrator so it can query reagentc /info."
            )

        self.usb_disks = self.rescue_builder.list_usb_disks()
        choices = [u.display_name for u in self.usb_disks]
        self.rescue_usb_combo["values"] = choices
        if choices:
            self.rescue_usb_var.set(choices[0])
        else:
            self.rescue_usb_var.set("No removable USB disks detected")

    def _start_build_ventoy_wim(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is currently running.")
            return
        out_wim = filedialog.asksaveasfilename(
            title="Save Bootable ShadowVault Rescue WIM (For Ventoy)",
            initialfile="ShadowVault_Rescue.wim",
            defaultextension=".wim",
            filetypes=[("Windows Imaging Format (Ventoy)", "*.wim")],
        )
        if not out_wim:
            return

        py_dir = self.rescue_py_var.get().strip()
        inject_drv = bool(self.rescue_drivers_var.get())

        self._worker_busy = True
        self._rescue_start_time = time.monotonic()
        self.btn_build_usb.config(state="disabled")
        self.btn_build_wim.config(state="disabled")
        self.rescue_progress["value"] = 0
        self.rescue_status_var.set("0% — Building ShadowVault_Rescue.wim for Ventoy...")
        self.rescue_elapsed_var.set("Elapsed: 00:00")
        self._tick_rescue_timer()
        self._append_log(self.rescue_log, f"Building Ventoy Rescue WIM -> {out_wim} ...")

        def _worker():
            try:
                out_path = self.rescue_builder.build_rescue_wim_for_ventoy(
                    Path(out_wim),
                    inject_host_drivers=inject_drv,
                    python_runtime_dir=Path(py_dir) if py_dir else None,
                    progress_cb=lambda m: self.after(0, self._append_log, self.rescue_log, m),
                    percent_cb=lambda pct, m: self.after(0, self._on_rescue_progress, pct, m),
                )
                msg = (
                    f"Built {out_path} successfully!\n\n"
                    "To boot with Ventoy:\n"
                    "1. Copy ShadowVault_Rescue.wim onto your Ventoy USB drive.\n"
                    "2. Ensure Ventoy's ventoy_wimboot.img plugin is in \\ventoy\\ on the USB.\n"
                    "3. Boot from the Ventoy USB and select ShadowVault_Rescue.wim."
                )
                self.after(0, self._on_rescue_done, msg, None)
            except Exception as exc:
                self.after(0, self._on_rescue_done, "", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _start_build_rescue_usb(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is currently running.")
            return
        if not self.usb_disks:
            messagebox.showwarning("No USB Found", "Insert a removable USB flash drive and click Refresh.")
            return
        sel_text = self.rescue_usb_var.get()
        target_usb = next((u for u in self.usb_disks if u.display_name == sel_text), None)
        if target_usb is None:
            messagebox.showwarning("Select USB", "Please select a valid removable USB disk.")
            return

        typed = simpledialog.askstring(
            "Confirm USB Format",
            f"WARNING: ALL DATA ON {target_usb.display_name} WILL BE PERMANENTLY ERASED!\n\n"
            f"Type 'DISK {target_usb.disk_number}' to confirm:",
            parent=self,
        )
        if not typed or typed.strip().upper() != f"DISK {target_usb.disk_number}":
            return

        py_dir = self.rescue_py_var.get().strip()
        inject_drv = bool(self.rescue_drivers_var.get())

        self._worker_busy = True
        self._rescue_start_time = time.monotonic()
        self.btn_build_usb.config(state="disabled")
        self.btn_build_wim.config(state="disabled")
        self.rescue_progress["value"] = 0
        self.rescue_status_var.set("0% — Starting Rescue USB build...")
        self.rescue_elapsed_var.set("Elapsed: 00:00")
        self._tick_rescue_timer()
        self._append_log(self.rescue_log, f"Starting Rescue USB build on {target_usb.display_name}...")

        def _worker():
            try:
                msg = self.rescue_builder.build_rescue_usb(
                    target_usb,
                    inject_host_drivers=inject_drv,
                    python_runtime_dir=Path(py_dir) if py_dir else None,
                    progress_cb=lambda m: self.after(0, self._append_log, self.rescue_log, m),
                    percent_cb=lambda pct, m: self.after(0, self._on_rescue_progress, pct, m),
                )
                self.after(0, self._on_rescue_done, msg, None)
            except Exception as exc:
                self.after(0, self._on_rescue_done, "", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _tick_rescue_timer(self) -> None:
        if not self._worker_busy or not hasattr(self, "_rescue_start_time") or self._rescue_start_time is None:
            return
        elapsed = time.monotonic() - self._rescue_start_time
        self.rescue_elapsed_var.set(f"Elapsed: {format_duration(elapsed)}")
        self.after(1000, self._tick_rescue_timer)

    def _on_rescue_progress(self, pct: float, msg: str) -> None:
        self.rescue_progress["value"] = pct
        self.rescue_status_var.set(f"{pct:.0f}% — {msg}")

    def _on_rescue_done(self, msg: str, err: Optional[str]) -> None:
        self._worker_busy = False
        self._rescue_start_time = None
        self.btn_build_usb.config(state="normal")
        self.btn_build_wim.config(state="normal")
        if err:
            self.rescue_status_var.set(f"Failed: {err}")
            self._append_log(self.rescue_log, f"ERROR: {err}")
            messagebox.showerror("Rescue USB Build Failed", err)
        else:
            self.rescue_progress["value"] = 100
            self.rescue_status_var.set("100% — Rescue USB ready.")
            self._append_log(self.rescue_log, msg)
            messagebox.showinfo("Rescue USB Ready", msg)

    # --------------------------------------------------------- BitLocker Dialogs
    def _unlock_bitlocker_dialog(self) -> None:
        drv = simpledialog.askstring(
            "Unlock BitLocker Drive",
            "Enter the locked drive letter to unlock (e.g. D: or E:):",
            parent=self,
        )
        if not drv:
            return
        use_key = messagebox.askyesno(
            "Unlock Method",
            f"Unlock {drv.upper()} using a 48-digit BitLocker Recovery Key?\n\n"
            "Click Yes for 48-digit Recovery Key, or No for Password.",
            parent=self,
        )
        try:
            if use_key:
                key = simpledialog.askstring(
                    "BitLocker Recovery Key",
                    f"Enter 48-digit Recovery Key for {drv.upper()}:",
                    parent=self,
                )
                if not key:
                    return
                out = self.bitlocker.unlock_with_recovery_key(drv, key)
            else:
                pwd = simpledialog.askstring(
                    "BitLocker Password",
                    f"Enter BitLocker Password for {drv.upper()}:",
                    show="*",
                    parent=self,
                )
                if not pwd:
                    return
                out = self.bitlocker.unlock_with_password(drv, pwd)
            self._refresh_drives()
            messagebox.showinfo("BitLocker Unlocked", out)
        except Exception as exc:
            messagebox.showerror("BitLocker Unlock Failed", str(exc))

    def _show_recovery_key_dialog(self) -> None:
        drv = simpledialog.askstring(
            "BitLocker Recovery Key",
            "Enter drive letter to view BitLocker 48-digit Recovery Key (e.g. C:):",
            initialvalue="C:",
            parent=self,
        )
        if not drv:
            return
        try:
            keys = self.bitlocker.get_recovery_passwords(drv)
            if not keys:
                messagebox.showinfo("BitLocker", f"No BitLocker recovery keys found for {drv.upper()}.")
            else:
                joined = "\n".join(keys)
                messagebox.showinfo(
                    f"BitLocker Recovery Key ({drv.upper()})",
                    f"Save this key in a safe place (NOT on your Rescue USB):\n\n{joined}",
                )
        except Exception as exc:
            messagebox.showerror("BitLocker Error", str(exc))

    # ---------------------------------------- Hardware Prep & Sysprep Dialogs
    def _run_hardware_prep_dialog(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is already running.")
            return
        target_disp = self.res_target_var.get().strip()
        default_drv = target_disp.split()[0] if target_disp else ("C:" if self.in_winpe else "E:")
        drv = simpledialog.askstring(
            "Dissimilar Hardware Prep",
            "Enter the offline restored Windows drive letter (e.g. C: in WinPE, E: in Windows):",
            initialvalue=default_drv,
            parent=self,
        )
        if not drv:
            return
        inject = messagebox.askyesno(
            "Inject New Hardware Drivers?",
            "Do you have a folder of new motherboard/NVMe/RAID .inf drivers to inject via DISM?",
            parent=self,
        )
        drivers_dir = None
        if inject:
            chosen = filedialog.askdirectory(title="Select Folder Containing New PC Storage/Chipset .inf Drivers")
            if chosen:
                drivers_dir = Path(chosen)

        clear_md = messagebox.askyesno(
            "Clear MountedDevices?",
            "Clear stale MountedDevices registry entries so Windows cleanly reassigns drive letters?",
            parent=self,
        )

        self._worker_busy = True
        self.btn_start_res.config(state="disabled")
        self._append_log(self.res_log, f"Starting Dissimilar Hardware Prep on {drv.upper()}...")

        def _worker():
            try:
                report = self.hardware_prep.prepare_dissimilar_hardware(
                    drv,
                    drivers_dir=drivers_dir,
                    enable_generic_storage=True,
                    clear_mounted_devices=clear_md,
                    repair_boot=True,
                    progress_cb=lambda m: self.after(0, self._append_log, self.res_log, m),
                )
                summary = (
                    f"Dissimilar hardware prep succeeded on {report.target_drive} ({report.control_set}).\n"
                    f"BOOT_START enabled: {', '.join(report.services_enabled) or 'None'}\n"
                    f"Custom drivers injected: {'Yes' if report.drivers_injected else 'No'}\n"
                    f"Bootloader repaired: {'Yes' if report.boot_repaired else 'No'}"
                )
                self.after(0, self._on_restore_done, summary)
            except Exception as exc:
                self.after(0, self._on_restore_error, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _sysprep_preflight_dialog(self) -> None:
        res = self.sysprep.preflight_check()
        lines = [
            f"Ready for Sysprep: {'YES' if res.ready else 'NO'}",
            f"Administrator: {'Yes' if res.is_admin else 'No'}",
            f"ImageState: {res.image_state}",
            f"BitLocker (OS): {res.bitlocker_status}",
        ]
        if res.blockers:
            lines.append("\nBlockers:")
            lines.extend(f"  - {b}" for b in res.blockers)
        if res.warnings:
            lines.append("\nWarnings / Notes:")
            lines.extend(f"  - {w}" for w in res.warnings)
        messagebox.showinfo("Sysprep Pre-Flight Check", "\n".join(lines))

    def _sysprep_generate_unattend_dialog(self) -> None:
        out = filedialog.asksaveasfilename(
            title="Save Sysprep unattend.xml",
            initialfile="unattend.xml",
            defaultextension=".xml",
            filetypes=[("XML Files", "*.xml")],
        )
        if not out:
            return
        skip_oobe = messagebox.askyesno(
            "OOBE Options",
            "Include basic OOBE skip settings (HideEULAPage, HideWirelessSetupInOOBE)?",
            parent=self,
        )
        try:
            saved = self.sysprep.generate_unattend_xml(Path(out), skip_machine_oobe=skip_oobe)
            self._append_log(self.rescue_log, f"Generated Sysprep unattend.xml at {saved}")
            messagebox.showinfo("Generated", f"Saved valid unattend.xml to:\n{saved}")
        except Exception as exc:
            messagebox.showerror("Error", str(exc))

    def _sysprep_launch_dialog(self) -> None:
        typed = simpledialog.askstring(
            "Confirm Sysprep Generalize & Shutdown",
            "WARNING: Sysprep will generalize this Windows installation (stripping hardware bindings\n"
            "and SIDs) and SHUT DOWN this PC so you can capture a golden image from your Rescue USB.\n\n"
            "Type 'SYSPREP' to confirm:",
            parent=self,
        )
        if not typed or typed.strip().upper() != "SYSPREP":
            return
        try:
            cmd = self.sysprep.run_sysprep(mode="oobe", generalize=True, action="shutdown")
            self._append_log(self.rescue_log, f"Launched Sysprep: {' '.join(cmd)}")
        except Exception as exc:
            messagebox.showerror("Sysprep Error", str(exc))

    # ---------------------------------------- Whole-Disk & Bare-Metal Dialogs
    def _start_whole_disk_backup_dialog(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is already running.")
            return
        dest_dir = self.bak_dest_var.get().strip()
        if not dest_dir:
            messagebox.showwarning("No Destination", "Choose a destination folder on another physical drive first.")
            return
        disks = list_physical_disks()
        if not disks:
            messagebox.showerror("No Disks", "Could not enumerate physical disks.")
            return
        listing = "\n".join(d.display_name for d in disks)
        disk_str = simpledialog.askstring(
            "Whole Physical Disk Backup (All Partitions)",
            f"Available Physical Disks:\n{listing}\n\nEnter Disk Number to image (e.g. 0):",
            initialvalue="0",
            parent=self,
        )
        if disk_str is None:
            return
        try:
            disk_num = int(disk_str.strip())
        except ValueError:
            messagebox.showerror("Invalid Input", "Please enter a numeric disk number.")
            return

        comp = self.bak_comp_var.get()
        verify_after = bool(self.bak_verify_var.get())
        self._worker_busy = True
        self._active_cancel = threading.Event()
        self.btn_start_bak.config(state="disabled")
        self.btn_cancel_bak.config(state="normal")
        self.bak_progress["value"] = 0
        self.stat_speed_var.set("0.0 MiB/s")
        self.stat_written_var.set("0 B")
        self.stat_skipped_var.set("0 B")
        self.stat_elapsed_var.set("00:00")
        self.stat_eta_var.set("--:--")
        self._log_backup(f"Starting whole-disk backup of Disk {disk_num} -> {dest_dir} (compression={comp})...")

        def _worker():
            try:
                bundle = create_whole_disk_image(
                    disk_num,
                    Path(dest_dir),
                    compression=comp,
                    verify_after=verify_after,
                    cancel_event=self._active_cancel,
                    progress_cb=lambda p: self.after(0, self._on_backup_progress, p),
                    log_cb=lambda m: self.after(0, self._log_backup, m),
                    vss_manager=self.vss,
                    history_store=self.history,
                )
                self.after(
                    0,
                    self._on_whole_disk_backup_done,
                    f"Whole-disk backup complete: {Path(dest_dir) / bundle.bundle_name} "
                    f"({len(bundle.partitions)} partitions in {format_duration(bundle.duration_seconds)})",
                )
            except Exception as exc:
                self.after(0, self._on_backup_error, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_whole_disk_backup_done(self, summary: str) -> None:
        self._worker_busy = False
        self.btn_start_bak.config(state="normal")
        self.btn_cancel_bak.config(state="disabled")
        self.bak_progress["value"] = 100
        self.bak_status_var.set("Whole-disk backup completed successfully.")
        self._log_backup(summary)
        self._refresh_history()
        messagebox.showinfo("Whole-Disk Backup Complete", summary)

    def _bare_metal_restore_dialog(self) -> None:
        if self._worker_busy:
            messagebox.showinfo("Busy", "Another operation is already running.")
            return
        use_bundle = messagebox.askyesno(
            "Select Backup Source",
            "Restore a whole-disk .svdisk bundle folder?\n\n"
            "Click Yes to choose a .svdisk folder, or No to auto-partition a blank disk from the selected .svimg file.",
            parent=self,
        )
        if use_bundle:
            chosen = filedialog.askdirectory(title="Select Whole-Disk .svdisk Bundle Folder")
            if not chosen:
                return
            source_path = Path(chosen)
        else:
            img = self.res_image_var.get().strip()
            if not img:
                messagebox.showwarning("No Image", "Select a .svimg file first.")
                return
            source_path = Path(img)

        disks = list_physical_disks()
        listing = "\n".join(d.display_name for d in disks) or "(No disks enumerated)"
        disk_str = simpledialog.askstring(
            "Bare-Metal Restore Target Disk",
            f"Physical Disks:\n{listing}\n\nEnter Target Blank Disk Number to clean & partition:",
            parent=self,
        )
        if disk_str is None:
            return
        try:
            disk_num = int(disk_str.strip())
        except ValueError:
            messagebox.showerror("Invalid Input", "Please enter a numeric disk number.")
            return

        dry_run = bool(self.res_dryrun_var.get())
        if not dry_run:
            typed = simpledialog.askstring(
                "Confirm Destructive Bare-Metal Restore",
                f"WARNING: ALL PARTITIONS AND DATA ON PHYSICAL DISK {disk_num} WILL BE WIPED!\n\n"
                f"Type 'DISK {disk_num}' to confirm:",
                parent=self,
            )
            if not typed or typed.strip().upper() != f"DISK {disk_num}":
                return

        self._worker_busy = True
        self._active_cancel = threading.Event()
        self.btn_start_res.config(state="disabled")
        self.btn_cancel_res.config(state="normal")
        self.res_progress["value"] = 0
        self._append_log(self.res_log, f"Starting bare-metal restore of {source_path} -> Disk {disk_num} (dry_run={dry_run})...")

        def _worker():
            try:
                msg = bare_metal_restore(
                    source_path,
                    disk_num,
                    dry_run=dry_run,
                    repair_boot=bool(self.res_boot_repair_var.get()),
                    cancel_event=self._active_cancel,
                    progress_cb=lambda p: self.after(0, self._on_restore_progress, p),
                    log_cb=lambda m: self.after(0, self._append_log, self.res_log, m),
                    history_store=self.history,
                )
                self.after(0, self._on_restore_done, msg)
            except Exception as exc:
                self.after(0, self._on_restore_error, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    # ========================================================== TAB 5: SHADOWS
    def _build_shadows_tab(self) -> None:
        card = ttk.Frame(self.tab_shadows, style="Card.TFrame", padding=12)
        card.pack(fill="both", expand=True)

        top = ttk.Frame(card, style="Card.TFrame")
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Active Windows Volume Shadow Copies (VSS)", style="Section.TLabel").pack(side="left")
        ttk.Button(top, text="Refresh", style="Secondary.TButton", command=self._refresh_shadows).pack(side="right")
        ttk.Button(top, text="Delete Selected", style="Danger.TButton", command=self._delete_shadow).pack(side="right", padx=(0, 8))
        ttk.Button(top, text="Storage Summary", style="Secondary.TButton", command=self._show_vss_storage).pack(side="right", padx=(0, 8))

        cols = ("id", "device", "volume", "date")
        self.shd_tree = ttk.Treeview(card, columns=cols, show="headings")
        for key, title, w in [
            ("id", "Shadow ID", 270),
            ("device", "Device Object", 320),
            ("volume", "Volume", 200),
            ("date", "Created", 150),
        ]:
            self.shd_tree.heading(key, text=title)
            self.shd_tree.column(key, width=w, anchor="w")
        self.shd_tree.pack(fill="both", expand=True)

    def _refresh_shadows(self) -> None:
        for item in self.shd_tree.get_children():
            self.shd_tree.delete(item)
        try:
            for s in self.vss.list_snapshots():
                self.shd_tree.insert("", "end", values=(s.shadow_id, s.device_object, s.volume_name, s.install_date))
        except Exception as exc:
            messagebox.showerror("VSS Query Error", str(exc))

    def _delete_shadow(self) -> None:
        sel = self.shd_tree.selection()
        if not sel:
            return
        sid = self.shd_tree.item(sel[0], "values")[0]
        if not messagebox.askyesno("Delete Snapshot", f"Delete VSS shadow copy {sid}?"):
            return
        try:
            self.vss.delete_snapshot(sid)
            self._refresh_shadows()
        except Exception as exc:
            messagebox.showerror("Delete Shadow Error", str(exc))

    def _show_vss_storage(self) -> None:
        summary = self.vss.get_shadow_storage_summary()
        messagebox.showinfo("VSS Shadow Storage", summary or "No output returned.")

    # ========================================================== TAB 5: HISTORY
    def _build_history_tab(self) -> None:
        card = ttk.Frame(self.tab_history, style="Card.TFrame", padding=12)
        card.pack(fill="both", expand=True)

        top = ttk.Frame(card, style="Card.TFrame")
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Backup & Restore History", style="Section.TLabel").pack(side="left")
        ttk.Button(top, text="Refresh", style="Secondary.TButton", command=self._refresh_history).pack(side="right")
        ttk.Button(top, text="Open Logs Folder", style="Secondary.TButton", command=self._open_logs_folder).pack(side="right", padx=(0, 8))

        cols = ("time", "op", "status", "source", "dest", "stored", "dur", "msg")
        self.hist_tree = ttk.Treeview(card, columns=cols, show="headings")
        for key, title, w in [
            ("time", "Timestamp", 150),
            ("op", "Operation", 80),
            ("status", "Status", 75),
            ("source", "Source", 120),
            ("dest", "Destination", 190),
            ("stored", "Size", 90),
            ("dur", "Duration", 75),
            ("msg", "Details", 210),
        ]:
            self.hist_tree.heading(key, text=title)
            self.hist_tree.column(key, width=w, anchor="w")
        self.hist_tree.pack(fill="both", expand=True)

    def _refresh_history(self) -> None:
        for item in self.hist_tree.get_children():
            self.hist_tree.delete(item)
        for h in self.history.load():
            self.hist_tree.insert(
                "",
                "end",
                values=(
                    h.timestamp,
                    h.operation.upper(),
                    h.status.upper(),
                    h.source,
                    h.destination,
                    format_bytes(h.stored_bytes or h.raw_bytes),
                    format_duration(h.duration_seconds),
                    h.message,
                ),
            )

    def _open_logs_folder(self) -> None:
        log_dir = get_data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(log_dir))  # type: ignore[attr-defined]

    # ------------------------------------------------------------ Shared Helpers
    def _refresh_drives(self) -> None:
        self.drives = list_drives()
        for item in self.drive_tree.get_children():
            self.drive_tree.delete(item)

        src_choices: List[str] = []
        non_os_choices: List[str] = []
        for d in self.drives:
            tag = " [OS]" if d.is_system else ""
            row_tags = ()
            if d.bitlocker_locked:
                row_tags = ("locked_drive",)
            elif d.is_system:
                row_tags = ("os_drive",)
            self.drive_tree.insert(
                "",
                "end",
                tags=row_tags,
                values=(
                    f"{d.letter}{tag}",
                    d.label or "Local Disk",
                    d.filesystem,
                    d.drive_type,
                    format_bytes(d.total_bytes),
                    format_bytes(d.used_bytes),
                    format_bytes(d.free_bytes),
                    "Yes" if d.vss_supported else "No",
                    d.bitlocker_status,
                ),
            )
            src_choices.append(d.display_name)
            # In WinPE, C: is offline so allow all drives except the active RAM drive (X:)
            if not d.is_system:
                non_os_choices.append(d.display_name)

        self.sch_src_combo["values"] = src_choices
        if src_choices and not self.sch_src_var.get():
            self.sch_src_var.set(src_choices[0])

        self.res_target_combo["values"] = non_os_choices
        if non_os_choices and not self.res_target_var.get():
            self.res_target_var.set(non_os_choices[0])

    def _cancel_active(self) -> None:
        if self._active_cancel:
            self._active_cancel.set()

    @staticmethod
    def _append_log(widget: tk.Text, message: str) -> None:
        widget.config(state="normal")
        widget.insert("end", message.rstrip() + "\n")
        widget.see("end")
        widget.config(state="disabled")


def launch_gui() -> None:
    _enable_high_dpi()
    app = ShadowVaultApp()
    app.mainloop()

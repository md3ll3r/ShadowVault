"""Configuration, elevation helpers, logging, and job history storage."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional


APP_NAME = "ShadowVault"
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB chunks


def is_admin() -> bool:
    """Return True if the current process has Windows Administrator privileges."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin(args: Optional[List[str]] = None) -> bool:
    """Prompt UAC to relaunch the current Python application or frozen .exe elevated."""
    if os.name != "nt":
        return False
    executable = sys.executable
    if args is None:
        args = sys.argv[1:]
    if getattr(sys, "frozen", False):
        params_list = list(args)
    else:
        params_list = ["-m", "shadowvault"] + list(args)
    params = " ".join(f'"{p}"' if " " in p else p for p in params_list)
    rc = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", executable, params, os.getcwd(), 1
    )
    return int(rc) > 32


def get_data_dir() -> Path:
    """Return a writable application data directory for configs, schedules, and logs."""
    candidates = []
    program_data = os.environ.get("ProgramData")
    if program_data and is_admin():
        candidates.append(Path(program_data) / APP_NAME)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / APP_NAME)
    candidates.append(Path.home() / f".{APP_NAME.lower()}")

    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            test_file = path / ".write_test"
            test_file.write_text("ok", encoding="utf-8")
            test_file.unlink(missing_ok=True)
            return path
        except OSError:
            continue
    fallback = Path.cwd() / ".shadowvault_data"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def setup_logging(log_dir: Optional[Path] = None) -> logging.Logger:
    """Configure rotating-style file + console logging."""
    logger = logging.getLogger("shadowvault")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    target_dir = log_dir or (get_data_dir() / "logs")
    target_dir.mkdir(parents=True, exist_ok=True)
    log_file = target_dir / f"shadowvault_{datetime.now().strftime('%Y%m%d')}.log"

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def format_bytes(num_bytes: int) -> str:
    """Human-readable byte formatter (e.g., 12.4 GiB)."""
    if num_bytes < 0:
        return f"-{format_bytes(-num_bytes)}"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    value = float(num_bytes)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def format_duration(seconds: float) -> str:
    """Format duration in seconds to HH:MM:SS or MM:SS."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


@dataclass
class HistoryEntry:
    timestamp: str
    operation: str  # backup | restore | extract | verify
    status: str  # success | failed | cancelled
    source: str
    destination: str
    raw_bytes: int = 0
    stored_bytes: int = 0
    duration_seconds: float = 0.0
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class HistoryStore:
    """JSON-backed history of backup, verify, and restore operations."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (get_data_dir() / "history.json")

    def load(self) -> List[HistoryEntry]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return [HistoryEntry(**item) for item in raw if isinstance(item, dict)]
        except Exception:
            return []

    def append(self, entry: HistoryEntry, max_entries: int = 200) -> None:
        entries = self.load()
        entries.insert(0, entry)
        entries = entries[:max_entries]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps([asdict(e) for e in entries], indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def now_iso() -> str:
        return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

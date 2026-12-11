"""Windows Task Scheduler integration for automated VSS hot backups."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .config import get_data_dir
from .drives import normalize_drive_letter

logger = logging.getLogger("shadowvault.scheduler")

TASK_FOLDER = "\\ShadowVault\\"
VALID_FREQUENCIES = ("DAILY", "WEEKLY", "MONTHLY", "ONSTART")
VALID_DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


class SchedulerError(RuntimeError):
    """Raised when a Windows Task Scheduler operation fails."""


@dataclass
class ScheduledBackupJob:
    name: str
    source_drive: str
    dest_dir: str
    frequency: str  # DAILY | WEEKLY | MONTHLY | ONSTART
    start_time: str = "02:00"  # HH:MM (24-hour)
    day_of_week: str = "SUN"  # for WEEKLY
    day_of_month: int = 1  # for MONTHLY
    compression: str = "zstd-balanced"
    backup_type: str = "incremental"  # full | incremental | differential
    keep_count: int = 5
    verify_after: bool = False
    enabled: bool = True

    @property
    def task_name(self) -> str:
        return f"{TASK_FOLDER}{self.name}"


def sanitize_job_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", name.strip())
    cleaned = cleaned.strip("_")
    if not cleaned:
        raise SchedulerError("Job name must contain at least one letter or digit.")
    return cleaned[:48]


def validate_time_hhmm(time_str: str) -> str:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", time_str.strip())
    if not m:
        raise SchedulerError(f"Invalid 24-hour time {time_str!r}; expected HH:MM (e.g. 02:30).")
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


class TaskSchedulerManager:
    """Create, query, run, enable/disable, and delete Windows Scheduled Backup tasks."""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        project_root: Optional[Path] = None,
        runner=None,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir else get_data_dir()
        self.store_path = self.data_dir / "schedules.json"
        self.jobs_dir = self.data_dir / "jobs"
        self.project_root = (
            Path(project_root) if project_root else Path(__file__).resolve().parent.parent
        )
        self._runner = runner or self._default_run

    @staticmethod
    def _default_run(cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _load_store(self) -> Dict[str, ScheduledBackupJob]:
        if not self.store_path.exists():
            return {}
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            jobs: Dict[str, ScheduledBackupJob] = {}
            for item in raw:
                if isinstance(item, dict) and item.get("name"):
                    job = ScheduledBackupJob(**item)
                    jobs[job.name] = job
            return jobs
        except Exception:
            return {}

    def _save_store(self, jobs: Dict[str, ScheduledBackupJob]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [asdict(j) for j in jobs.values()]
        self.store_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _write_job_launcher(self, job: ScheduledBackupJob) -> Path:
        """Write a small `.cmd` wrapper so `schtasks /TR` stays short and reliable."""
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        launcher = self.jobs_dir / f"{job.name}.cmd"
        log_dir = self.data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"job_{job.name}.log"

        python_exe = sys.executable
        verify_flag = " --verify" if job.verify_after else ""
        keep_flag = f" --keep {int(job.keep_count)}" if job.keep_count > 0 else ""

        if getattr(sys, "frozen", False):
            invoke = f'"{python_exe}" backup '
        else:
            invoke = f'"{python_exe}" -m shadowvault backup '

        script = (
            "@echo off\r\n"
            f'cd /d "{self.project_root}"\r\n'
            f'{invoke}'
            f'--source "{job.source_drive}" '
            f'--dest "{job.dest_dir}" '
            f'--type {job.backup_type} '
            f'--compression {job.compression}{keep_flag}{verify_flag} '
            f'>> "{log_file}" 2>&1\r\n'
        )
        launcher.write_text(script, encoding="utf-8")
        return launcher

    def build_schtasks_create_cmd(self, job: ScheduledBackupJob, launcher: Path) -> List[str]:
        freq = job.frequency.upper().strip()
        if freq not in VALID_FREQUENCIES:
            raise SchedulerError(f"Unsupported frequency {freq!r}; choose from {VALID_FREQUENCIES}.")

        cmd = [
            "schtasks",
            "/Create",
            "/F",
            "/RL",
            "HIGHEST",
            "/TN",
            job.task_name,
            "/TR",
            f'"{launcher}"',
            "/SC",
            freq,
        ]
        if freq == "DAILY":
            cmd += ["/ST", validate_time_hhmm(job.start_time)]
        elif freq == "WEEKLY":
            dow = job.day_of_week.upper().strip()
            if dow not in VALID_DAYS:
                raise SchedulerError(f"Invalid day_of_week {dow!r}; choose from {VALID_DAYS}.")
            cmd += ["/D", dow, "/ST", validate_time_hhmm(job.start_time)]
        elif freq == "MONTHLY":
            dom = max(1, min(28, int(job.day_of_month)))
            cmd += ["/D", str(dom), "/ST", validate_time_hhmm(job.start_time)]
        elif freq == "ONSTART":
            pass
        return cmd

    def create_job(self, job: ScheduledBackupJob) -> ScheduledBackupJob:
        """Create or update a Windows Scheduled Task and persist its configuration."""
        job.name = sanitize_job_name(job.name)
        job.source_drive = normalize_drive_letter(job.source_drive)
        job.frequency = job.frequency.upper().strip()
        if job.frequency != "ONSTART":
            job.start_time = validate_time_hhmm(job.start_time)

        launcher = self._write_job_launcher(job)
        cmd = self.build_schtasks_create_cmd(job, launcher)

        res = self._runner(cmd, timeout=30)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "schtasks /Create failed").strip()
            raise SchedulerError(
                f"Failed to register Windows Scheduled Task '{job.task_name}': {err}"
            )

        if not job.enabled:
            self.set_enabled(job.name, False, update_store=False)

        jobs = self._load_store()
        jobs[job.name] = job
        self._save_store(jobs)
        logger.info("Scheduled backup job '%s' saved (%s).", job.name, job.frequency)
        return job

    def list_jobs(self) -> List[ScheduledBackupJob]:
        return list(self._load_store().values())

    def delete_job(self, name: str) -> None:
        safe_name = sanitize_job_name(name)
        task_name = f"{TASK_FOLDER}{safe_name}"
        res = self._runner(["schtasks", "/Delete", "/TN", task_name, "/F"], timeout=30)
        # Ignore "cannot find the file specified" when task was already removed manually
        if res.returncode != 0 and "cannot find" not in (res.stderr or "").lower():
            logger.warning("schtasks /Delete returned %s: %s", res.returncode, res.stderr)

        launcher = self.jobs_dir / f"{safe_name}.cmd"
        launcher.unlink(missing_ok=True)

        jobs = self._load_store()
        jobs.pop(safe_name, None)
        self._save_store(jobs)

    def set_enabled(self, name: str, enabled: bool, *, update_store: bool = True) -> None:
        safe_name = sanitize_job_name(name)
        task_name = f"{TASK_FOLDER}{safe_name}"
        flag = "/ENABLE" if enabled else "/DISABLE"
        res = self._runner(["schtasks", "/Change", "/TN", task_name, flag], timeout=30)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "schtasks /Change failed").strip()
            raise SchedulerError(f"Failed to update task '{task_name}': {err}")
        if update_store:
            jobs = self._load_store()
            if safe_name in jobs:
                jobs[safe_name].enabled = enabled
                self._save_store(jobs)

    def run_now(self, name: str) -> None:
        safe_name = sanitize_job_name(name)
        task_name = f"{TASK_FOLDER}{safe_name}"
        res = self._runner(["schtasks", "/Run", "/TN", task_name], timeout=30)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "schtasks /Run failed").strip()
            raise SchedulerError(f"Failed to trigger task '{task_name}': {err}")

    def query_task_status(self, name: str) -> Dict[str, str]:
        """Return live Next Run Time / Status from Windows Task Scheduler."""
        safe_name = sanitize_job_name(name)
        task_name = f"{TASK_FOLDER}{safe_name}"
        try:
            res = self._runner(
                ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST", "/V"],
                timeout=15,
            )
        except Exception:
            return {"Status": "Unavailable", "Next Run Time": "N/A", "Last Run Time": "N/A"}
        if res.returncode != 0:
            return {"Status": "Not Registered", "Next Run Time": "N/A", "Last Run Time": "N/A"}

        info: Dict[str, str] = {}
        for line in (res.stdout or "").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                k = k.strip()
                v = v.strip()
                if k in ("Status", "Next Run Time", "Last Run Time", "Last Result"):
                    info[k] = v
        return info

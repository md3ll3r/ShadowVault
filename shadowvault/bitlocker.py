"""BitLocker Drive Encryption detection, unlocking, and protector helpers."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Dict, List, Optional

from .drives import normalize_drive_letter

logger = logging.getLogger("shadowvault.bitlocker")

RECOVERY_KEY_PATTERN = re.compile(r"^(\d{6}-){7}\d{6}$")


class BitLockerError(RuntimeError):
    """Raised when a BitLocker (`manage-bde`) operation fails."""


@dataclass
class BitLockerInfo:
    drive_letter: str
    protection_status: str = "Unknown"  # On | Off | Unknown
    lock_status: str = "Unknown"  # Unlocked | Locked | Unknown
    conversion_status: str = "Unknown"  # Fully Encrypted | Fully Decrypted | ...
    encryption_method: str = "None"
    percentage_encrypted: float = 0.0

    @property
    def is_encrypted(self) -> bool:
        conv = self.conversion_status.lower()
        return (
            self.percentage_encrypted > 0.0
            or "encrypted" in conv and "decrypted" not in conv
            or "encryption in progress" in conv
            or self.protection_status.lower() == "on"
        )

    @property
    def is_locked(self) -> bool:
        return self.lock_status.lower() == "locked"

    @property
    def badge(self) -> str:
        if self.is_locked:
            return "Locked"
        if self.protection_status.lower() == "on":
            return "On (Unlocked)"
        if self.is_encrypted and self.protection_status.lower() == "off":
            return "Suspended"
        if "decrypted" in self.conversion_status.lower():
            return "Off"
        return "Unknown"


def validate_recovery_key(key: str) -> str:
    """Validate and normalize a 48-digit Windows BitLocker recovery password."""
    cleaned = key.strip().replace(" ", "")
    # Allow 48 contiguous digits and auto-hyphenate into 8 groups of 6
    if re.fullmatch(r"\d{48}", cleaned):
        cleaned = "-".join(cleaned[i : i + 6] for i in range(0, 48, 6))
    if not RECOVERY_KEY_PATTERN.fullmatch(cleaned):
        raise BitLockerError(
            "Invalid BitLocker recovery key format. Expected 48 digits "
            "(8 groups of 6 digits separated by hyphens, e.g. 123456-123456-...)."
        )
    return cleaned


def parse_manage_bde_status(output: str) -> Dict[str, BitLockerInfo]:
    """Parse `manage-bde -status` output into a dict keyed by drive letter (e.g., 'C:')."""
    results: Dict[str, BitLockerInfo] = {}
    current: Optional[BitLockerInfo] = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        vol_match = re.match(r"^Volume\s+([A-Za-z]:)", line, re.IGNORECASE)
        if vol_match:
            letter = vol_match.group(1).upper()
            current = BitLockerInfo(drive_letter=letter)
            results[letter] = current
            continue

        if current is None or ":" not in line:
            continue

        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()

        if k == "conversion status":
            current.conversion_status = v
        elif k == "percentage encrypted":
            pct_match = re.search(r"(\d+(?:\.\d+)?)", v)
            if pct_match:
                current.percentage_encrypted = float(pct_match.group(1))
        elif k == "encryption method":
            current.encryption_method = v
        elif k == "protection status":
            if "protection on" in v.lower():
                current.protection_status = "On"
            elif "protection off" in v.lower():
                current.protection_status = "Off"
            else:
                current.protection_status = v
        elif k == "lock status":
            if "unlocked" in v.lower():
                current.lock_status = "Unlocked"
            elif "locked" in v.lower():
                current.lock_status = "Locked"
            else:
                current.lock_status = v

    return results


class BitLockerManager:
    """Query BitLocker encryption status and unlock/suspend volumes via `manage-bde`."""

    def __init__(self, runner=None) -> None:
        self._runner = runner or self._default_run

    @staticmethod
    def _default_run(
        cmd: List[str], *, input_text: Optional[str] = None, timeout: int = 30
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def list_all_statuses(self) -> Dict[str, BitLockerInfo]:
        """Return BitLocker status for all volumes (empty dict if unavailable/non-admin)."""
        if os.name != "nt" and self._runner == self._default_run:
            return {}
        try:
            res = self._runner(["manage-bde", "-status"], timeout=20)
            if res.returncode != 0 and not res.stdout:
                return {}
            return parse_manage_bde_status(res.stdout or "")
        except Exception as exc:
            logger.debug("manage-bde -status unavailable: %s", exc)
            return {}

    def get_status(self, drive_letter: str) -> BitLockerInfo:
        letter = normalize_drive_letter(drive_letter)
        if os.name != "nt" and self._runner == self._default_run:
            return BitLockerInfo(drive_letter=letter)
        try:
            res = self._runner(["manage-bde", "-status", letter], timeout=20)
            parsed = parse_manage_bde_status(res.stdout or "")
            return parsed.get(letter, BitLockerInfo(drive_letter=letter))
        except Exception:
            return BitLockerInfo(drive_letter=letter)

    def unlock_with_password(self, drive_letter: str, password: str) -> str:
        """Unlock a BitLocker volume using a user password piped via stdin."""
        letter = normalize_drive_letter(drive_letter)
        if not password:
            raise BitLockerError("Password cannot be empty.")
        logger.info("Unlocking BitLocker volume %s with password", letter)
        res = self._runner(
            ["manage-bde", "-unlock", letter, "-Password"],
            input_text=f"{password}\n",
            timeout=30,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Failed to unlock BitLocker volume.").strip()
            raise BitLockerError(err)
        return (res.stdout or f"Unlocked {letter}").strip()

    def unlock_with_recovery_key(self, drive_letter: str, recovery_key: str) -> str:
        """Unlock a BitLocker volume using its 48-digit recovery password."""
        letter = normalize_drive_letter(drive_letter)
        normalized_key = validate_recovery_key(recovery_key)
        logger.info("Unlocking BitLocker volume %s with recovery key", letter)
        res = self._runner(
            ["manage-bde", "-unlock", letter, "-RecoveryPassword", normalized_key],
            timeout=30,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Failed to unlock with recovery key.").strip()
            raise BitLockerError(err)
        return (res.stdout or f"Unlocked {letter}").strip()

    def get_recovery_passwords(self, drive_letter: str) -> List[str]:
        """Extract 48-digit BitLocker recovery passwords for the drive (requires Admin)."""
        letter = normalize_drive_letter(drive_letter)
        res = self._runner(
            ["manage-bde", "-protectors", "-get", letter, "-Type", "RecoveryPassword"],
            timeout=20,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Could not query BitLocker protectors.").strip()
            raise BitLockerError(err)
        return re.findall(r"(?:\d{6}-){7}\d{6}", res.stdout or "")

    def suspend_protection(self, drive_letter: str, reboot_count: int = 1) -> str:
        """Temporarily suspend BitLocker protection (e.g., before firmware/boot updates)."""
        letter = normalize_drive_letter(drive_letter)
        count = max(0, min(15, int(reboot_count)))
        cmd = ["manage-bde", "-protectors", "-disable", letter, "-RebootCount", str(count)]
        res = self._runner(cmd, timeout=20)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Failed to suspend BitLocker.").strip()
            raise BitLockerError(err)
        return (res.stdout or f"Suspended BitLocker on {letter}").strip()

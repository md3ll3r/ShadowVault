"""Tkinter-free console PyInstaller entry point for ShadowVaultRescue.exe (WinPE / WinRE)."""

from __future__ import annotations

import sys
import traceback

from shadowvault.config import setup_logging
from shadowvault.rescue_shell import run_rescue_shell


def _main() -> int:
    try:
        setup_logging()
    except Exception:
        pass

    # If explicit CLI subcommands were passed (e.g. `ShadowVaultRescue.exe restore ...`), delegate to CLI
    if len(sys.argv) > 1:
        from shadowvault.cli import main as cli_main

        return cli_main(sys.argv[1:])

    return run_rescue_shell()


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except SystemExit:
        raise
    except Exception:
        print("\n[ShadowVaultRescue] Fatal error:")
        traceback.print_exc()
        try:
            input("\nPress Enter to drop to Command Prompt...")
        except Exception:
            pass
        raise SystemExit(1)

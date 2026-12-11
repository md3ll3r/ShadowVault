"""PyInstaller entry point for ShadowVault.exe."""

import os
import tempfile
import traceback
from pathlib import Path

from shadowvault.cli import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        tb = traceback.format_exc()
        try:
            log_path = Path(tempfile.gettempdir()) / "shadowvault_crash.log"
            log_path.write_text(tb, encoding="utf-8")
        except Exception:
            log_path = Path("shadowvault_crash.log")
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "ShadowVault Startup Error",
                f"{exc}\n\nFull traceback saved to:\n{log_path}",
            )
            root.destroy()
        except Exception:
            print(tb)
        raise SystemExit(1)

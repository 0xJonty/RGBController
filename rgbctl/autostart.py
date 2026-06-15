"""Windows autostart — non-admin Startup shortcut only (plan §3, §4).

SECURITY: we deliberately do NOT create an elevated "run at login without UAC"
scheduled task. That pattern is a known persistence/escalation vector and Defender
flags it. Instead we drop a plain .lnk in the user's Startup folder pointing at
`--apply-quit`, which applies the boot preset and exits. If a RAM (SMBus) color must
survive boot without elevation, use Save-to-Hardware so no software runs at boot.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SHORTCUT_NAME = "rgbctl.lnk"


def _startup_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _target() -> tuple[str, str]:
    """(exe, args) to launch at login. Frozen exe vs. dev python."""
    if getattr(sys, "frozen", False):
        return sys.executable, "--apply-quit"
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else sys.executable)
    return exe, f'"{Path.cwd() / "main.pyw"}" --apply-quit'


def enable() -> Path:
    """Create the Startup shortcut. Requires pywin32 (bundled in the build)."""
    from win32com.client import Dispatch  # type: ignore

    exe, args = _target()
    link = _startup_dir() / SHORTCUT_NAME
    link.parent.mkdir(parents=True, exist_ok=True)
    shell = Dispatch("WScript.Shell")
    sc = shell.CreateShortcut(str(link))
    sc.TargetPath = exe
    sc.Arguments = args
    sc.WorkingDirectory = str(Path(exe).parent)
    sc.Save()
    return link


def disable() -> None:
    link = _startup_dir() / SHORTCUT_NAME
    if link.exists():
        link.unlink()


def is_enabled() -> bool:
    return (_startup_dir() / SHORTCUT_NAME).exists()

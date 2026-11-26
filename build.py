"""Build a Windows --onedir bundle with PyInstaller.

--onedir starts faster than --onefile (no per-launch unpack). Bundles the modules/
directory (PawnIO .bin + pinned hash) and stages the installer beside the bundle.

SECURITY (plan §1, §8): this script verifies the bundled SmbusPIIX4.bin against its
pinned SHA-256 sidecar before building, so a tampered module can't ship in a release.

Run on Windows:  python build.py
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULE = ROOT / "modules" / "SmbusPIIX4.bin"
MODULE_SHA = MODULE.parent / "SmbusPIIX4.bin.sha256"


def _verify_module() -> None:
    if not MODULE.exists() or not MODULE_SHA.exists():
        print("WARNING: modules/SmbusPIIX4.bin or its .sha256 is missing; "
              "RAM (SMBus) control will be disabled at runtime until added.")
        return
    fields = MODULE_SHA.read_text().split()
    expected = fields[0].lower() if fields else ""
    actual = hashlib.sha256(MODULE.read_bytes()).hexdigest()
    if actual != expected:
        raise SystemExit(f"ABORT: SmbusPIIX4.bin hash mismatch (expected {expected}, "
                         f"got {actual}). Refusing to build a tampered bundle.")
    print("SmbusPIIX4.bin hash OK")


def main() -> int:
    if sys.platform != "win32":
        raise SystemExit("Run build.py with Windows Python.")
    _verify_module()
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", "rgbctl",
        "--windowed",                 # no console (.pyw equivalent)
        "--onedir",
        "--add-data", f"{ROOT / 'modules'};modules",
        # Backend modules are imported via __import__(f"rgbctl.backends.{name}", ...)
        # in registry.py — PyInstaller can't see dynamic strings, so list them explicitly.
        "--hidden-import", "rgbctl.backends.polychrome_usb",
        "--hidden-import", "rgbctl.backends.asrock_gpu_adl",
        "--hidden-import", "rgbctl.backends.ene_dram_smbus",
        "--hidden-import", "rgbctl.backends.mock",
        # hidapi is imported as "hid" at runtime inside polychrome_usb.detect().
        "--hidden-import", "hid",
        # pystray on Windows needs its win32 backend.
        "--hidden-import", "pystray._win32",
        # CustomTkinter loads theme JSON files at runtime; --collect-all bundles them.
        "--collect-all", "customtkinter",
        str(ROOT / "main.pyw"),
    ]
    print(" ".join(args))
    result = subprocess.call(args, cwd=ROOT)
    if result == 0:
        for name in ("Install RGBController.cmd", "Install RGBController.ps1"):
            shutil.copyfile(ROOT / "scripts" / name, ROOT / "dist" / name)
    return result


if __name__ == "__main__":
    raise SystemExit(main())

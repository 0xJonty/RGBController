"""rgbctl entrypoint.

Modes (plan: one-shot + tray hybrid):
  (default)      open the full window (tray-resident).
  --minimized    start hidden in the tray (manual launch for live effects).
  --apply-quit   detect, apply the startup preset, exit immediately. This is what
                 runs at boot via the Startup shortcut — near-zero idle footprint.

Packaged as main.pyw so the windowed build shows no console.
"""

from __future__ import annotations

import argparse
import logging
import sys

from .core import presets as presets_mod
from .core import registry
from .core.engine import Engine


def _startup_preset_name() -> str | None:
    return presets_mod.load_settings().get("startup_preset")


def run_apply_quit() -> int:
    """Headless: apply the configured startup preset once, then exit."""
    devices = registry.detect()
    if not devices:
        return 0
    engine = Engine(devices)
    name = _startup_preset_name()
    if name:
        preset = presets_mod.load(name)
        if preset:
            engine.apply_preset(preset)
    # If the startup mode is static, apply_preset already wrote once and no thread
    # is running — safe to exit. For animated startup modes we can't persist after
    # exit, so apply_quit only makes sense for static; force a single static write.
    engine.apply_once()
    engine.close()
    return 0


def run_gui(start_minimized: bool) -> int:
    from .ui.app import App
    from .ui.tray import Tray

    devices = registry.detect()
    engine = Engine(devices)

    # Apply startup preset on launch so the window opens reflecting current LEDs.
    name = _startup_preset_name()
    if name:
        preset = presets_mod.load(name)
        if preset:
            engine.apply_preset(preset)
    else:
        engine.start()

    app = App(engine, start_minimized=start_minimized)
    app.on_close = app.hide  # close-to-tray
    tray = Tray(app)
    tray.start()
    app.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="rgbctl")
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--apply-quit", action="store_true",
                   help="apply startup preset and exit (boot use)")
    g.add_argument("--minimized", action="store_true",
                   help="start hidden in the system tray")
    args = parser.parse_args(argv)

    if args.apply_quit:
        return run_apply_quit()
    return run_gui(start_minimized=args.minimized)


if __name__ == "__main__":
    sys.exit(main())

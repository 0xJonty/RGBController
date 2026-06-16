"""rgbctl entrypoint.

Modes:
  (default)      open the full window (tray-resident).
  --minimized    start hidden in the tray.
  --apply-quit   apply startup preset and exit (boot path).
  -v             verbose: show device detection and color-change output.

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
    # apply_quit only makes sense for static; force a single static write.
    engine.apply_once()
    engine.close()
    return 0


def run_gui(start_minimized: bool) -> int:
    from .ui.app import App
    from .ui.tray import Tray

    print("Starting...")
    devices = registry.detect()
    engine = Engine(devices)

    # Try startup preset, then last-used preset. If neither, skip hardware write
    # on launch so LEDs stay in their current state until the user interacts.
    name = _startup_preset_name() or presets_mod.load_last_preset()
    if name:
        preset = presets_mod.load(name)
        if preset:
            engine.apply_preset(preset)

    app = App(engine, start_minimized=start_minimized)
    app.on_close = app.hide  # close-to-tray
    tray = Tray(app)
    tray.start()
    print("Ready")
    app.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rgbctl")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="show device detection and color-change output")
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--apply-quit", action="store_true",
                   help="apply startup preset and exit (boot use)")
    g.add_argument("--minimized", action="store_true",
                   help="start hidden in the system tray")
    args = parser.parse_args(argv)

    level = logging.INFO if args.verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")

    if args.apply_quit:
        return run_apply_quit()
    return run_gui(start_minimized=args.minimized)


if __name__ == "__main__":
    sys.exit(main())

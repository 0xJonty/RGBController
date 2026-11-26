"""rgbctl entrypoint.

Modes:
  (default)      open the full window (tray-resident).
  --minimized    start hidden in the tray.
  --apply-quit   apply the startup preset once and exit.
  -v             verbose: show device detection and color-change output.

Packaged as main.pyw so the windowed build shows no console.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable

from .core import presets as presets_mod
from .core import registry
from .core.engine import Engine
from .core.schedule import DailySchedule

log = logging.getLogger(__name__)

def run_apply_quit() -> int:
    """Headless: apply the configured startup preset once, then exit."""
    preset = presets_mod.load(presets_mod.load_settings().get("startup_preset"))
    if preset is None:
        return 0
    engine = Engine(registry.detect())
    try:
        preset.mode = "static"
        engine.apply_preset(preset)
    finally:
        engine.close()
    return 0


def run_gui(start_minimized: bool, take_show_request: Callable[[], bool] | None = None) -> int:
    from .ui.app import App
    from .ui.tray import Tray

    print("Starting...")
    engine = Engine(registry.detect())
    try:
        settings = presets_mod.load_settings()
        app = App(engine, DailySchedule.from_settings(settings.get("schedule")))
        if not app.scheduler.tick():
            for key in ("startup_preset", "last_preset"):
                name = settings.get(key)
                if isinstance(name, str) and app.apply_preset(name):
                    break

        def tick_schedule():
            app.scheduler.tick()
            app.root.after(1000, tick_schedule)

        def check_for_show_request():
            if take_show_request():
                app.show()
            app.root.after(200, check_for_show_request)

        app.root.after(1000, tick_schedule)
        if take_show_request is not None:
            app.root.after(0, check_for_show_request)

        tray = Tray(app)
        try:
            if tray.start():
                app.on_close = app.hide
                if start_minimized:
                    app.hide()
            print("Ready")
            app.run()
        finally:
            tray.stop()
    finally:
        engine.close()
    return 0


def _run_windows(args: argparse.Namespace) -> int:
    import ctypes
    from ctypes import wintypes
    from pathlib import Path

    from .instance import WindowsInstance

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    is_admin = shell.IsUserAnAdmin
    is_admin.argtypes = ()
    is_admin.restype = wintypes.BOOL

    try:
        with WindowsInstance() as instance:
            if not instance.primary:
                if not (args.minimized or args.apply_quit):
                    instance.request_show()
                return 0
            if not getattr(sys, "frozen", False) or is_admin():
                if args.apply_quit:
                    return run_apply_quit()
                return run_gui(args.minimized, instance.take_show_request)
    except OSError:
        log.exception("RGBController could not start.")
        return 1

    # Release the session guard before an administrator-approved relaunch. An
    # ordinary launch can signal a running instance without prompting for UAC.
    execute = shell.ShellExecuteW
    execute.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int)
    execute.restype = wintypes.HINSTANCE
    arguments = []
    if args.minimized:
        arguments.append("--minimized")
    if args.apply_quit:
        arguments.append("--apply-quit")
    if args.verbose:
        arguments.append("--verbose")
    result = execute(None, "runas", sys.executable, " ".join(arguments),
                     str(Path(sys.executable).parent), 1)
    return 0 if result and result > 32 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rgbctl")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="show device detection and color-change output")
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--apply-quit", action="store_true",
                   help="apply the startup preset once and exit")
    g.add_argument("--minimized", action="store_true",
                   help="start hidden in the system tray")
    args = parser.parse_args(argv)

    level = logging.INFO if args.verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")

    if os.name != "nt":
        return run_apply_quit() if args.apply_quit else run_gui(args.minimized)
    return _run_windows(args)


if __name__ == "__main__":
    sys.exit(main())

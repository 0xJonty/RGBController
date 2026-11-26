"""rgbctl entrypoint.

Modes:
  (default)      open the full window (tray-resident).
  --minimized    start hidden in the tray.
  --apply-quit   apply the startup preset once and exit.
  -v             verbose: show device detection and color-change output.

Exit codes for --apply-quit:
  0  every detected device the preset names was written (named devices that were not
     detected are ignored), or no startup preset is configured (documented no-op:
     detection does not run, no hardware is touched)
  1  could not start (Windows session guard or elevated relaunch failed)
  2  the startup preset reached no device (it lists no zone of any detected device,
     or every write failed)
  3  a startup preset is configured but missing or unreadable
  4  partial: some devices were written, at least one failed
  5  another instance (e.g. the tray) owns the hardware; nothing was applied
Only the zones the preset lists are written, as static colors: a detected device's
unlisted zones are left as they are. Outcomes count only the detected devices with at
least one listed zone; any other device (unlisted, or listed with none of its zones)
is neither written nor counted, and a preset covering no detected device exits 2
without writing. When the frozen build relaunches itself elevated, the code reports
only the relaunch.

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
from .core.device import Device
from .core.engine import Engine
from .core.schedule import DailySchedule

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_START_FAILED = 1
EXIT_NO_DEVICE = 2
EXIT_PRESET_UNAVAILABLE = 3
EXIT_PARTIAL = 4
EXIT_BUSY = 5


def _close_devices(devices: list[Device]) -> None:
    for d in devices:
        try:
            d.close()
        except Exception as e:
            log.warning("closing %s failed: %s", d.name, e)


class _Owner:
    """Engine owner: closes the detected devices the engine does not drive, then
    every transport. The engine closes its own devices first."""

    def __init__(self, idle: list[Device], inventory: registry.Inventory):
        self._idle = idle
        self._inventory = inventory

    def close(self) -> None:
        _close_devices(self._idle)
        self._inventory.close()


def _open_engine(
    select: Callable[[list[Device]], list[Device]] | None = None,
) -> Engine:
    """Detect hardware and hand it to an engine that closes all of it.

    `select` picks the devices the engine drives (default: all). The rest are never
    written; the engine's owner still closes them and every transport.
    """
    inventory = registry.detect()
    try:
        found = inventory.devices
        devices = list(found) if select is None else select(found)
        driven = {id(d) for d in devices}
        idle = [d for d in found if id(d) not in driven]
        return Engine(devices, owner=_Owner(idle, inventory))
    except BaseException:
        # No engine to own shutdown: release devices, then their transports.
        _close_devices(inventory.devices)
        inventory.close()
        raise


def run_apply_quit() -> int:
    """Headless: apply the configured startup preset once, then exit (codes above)."""
    name = presets_mod.load_settings().get("startup_preset")
    if name is None or name == "":
        log.info("no startup preset configured; nothing to apply")
        return EXIT_OK
    preset = presets_mod.load(name)
    if preset is None:
        log.warning("startup preset %r is missing or unreadable", name)
        return EXIT_PRESET_UNAVAILABLE
    # Only zones the preset lists are written: the rest would get the fresh engine's
    # default white. A device with none of its zones listed is not driven at all.
    def covered(found: list[Device]) -> list[Device]:
        return [d for d in found
                if any(z.key in preset.zones.get(d.id, ()) for z in d.zones)]

    engine = _open_engine(covered)
    try:
        if not engine.devices:
            log.warning("startup preset %r names none of the detected devices' zones; "
                        "nothing written", name)
            return EXIT_NO_DEVICE
        preset.mode = "static"
        results = engine.apply_preset(preset, listed_zones_only=True)
    finally:
        engine.close()
    failed = {dev_id: err for dev_id, err in results.items() if err is not None}
    for dev_id, err in failed.items():
        log.warning("startup preset %r not written to %s: %s", name, dev_id, err)
    if not results or len(failed) == len(results):
        log.warning("startup preset %r reached no device", name)
        return EXIT_NO_DEVICE
    return EXIT_PARTIAL if failed else EXIT_OK


def run_gui(start_minimized: bool, take_show_request: Callable[[], bool] | None = None) -> int:
    from .ui.app import App
    from .ui.tray import Tray

    print("Starting...")
    engine = _open_engine()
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
                if args.apply_quit:
                    log.warning("another RGBController instance owns the hardware; "
                                "startup preset not applied")
                    return EXIT_BUSY
                if not args.minimized:
                    instance.request_show()
                return EXIT_OK
            if not getattr(sys, "frozen", False) or is_admin():
                if args.apply_quit:
                    return run_apply_quit()
                return run_gui(args.minimized, instance.take_show_request)
    except OSError:
        log.exception("RGBController could not start.")
        return EXIT_START_FAILED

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

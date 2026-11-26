"""--apply-quit exit codes (finding 9). Registry and presets are faked: no hardware,
no real APPDATA. The Windows launcher is exercised with fake session-guard and shell32
objects only."""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
import types

import pytest

from rgbctl import main
from rgbctl.core import registry
from rgbctl.core.color import RGB, Calibration
from rgbctl.core.device import DeviceWriteError, Zone
from rgbctl.core.presets import Preset, ZoneState
from rgbctl.core.registry import Inventory


class FakeDevice:
    native_modes: frozenset[str] = frozenset()

    def __init__(self, id: str, fail: bool = False, keys: tuple[str, ...] = ("a",)):
        self.id = id
        self.name = id
        self.bus = "fake"
        self.zones = [Zone(k, k.upper()) for k in keys]
        self.calibration = Calibration()
        self.fail = fail
        self.calls: list[tuple[dict, str, int]] = []
        self.closed = 0

    def apply(self, zone_colors, mode, speed):
        self.calls.append((dict(zone_colors), mode, speed))
        if self.fail:
            raise DeviceWriteError(f"{self.id} unreachable")

    def close(self):
        self.closed += 1


class FakeBackend:
    name = "fake"

    def __init__(self):
        self.closes = 0

    def close(self):
        self.closes += 1


@pytest.fixture
def env(monkeypatch):
    """Configurable settings/presets/detection; records whether detection ran."""
    state = {"settings": {}, "presets": {}, "devices": [], "detected": 0,
             "backend": FakeBackend()}

    def detect():
        state["detected"] += 1
        return Inventory(list(state["devices"]), [state["backend"]])

    monkeypatch.setattr(main.presets_mod, "load_settings", lambda: dict(state["settings"]))
    monkeypatch.setattr(main.presets_mod, "load",
                        lambda name: state["presets"].get(name) if isinstance(name, str) else None)
    monkeypatch.setattr(registry, "detect", detect)
    return state


def _preset(mode: str = "breathing") -> Preset:
    return Preset(name="Day", mode=mode, speed=4, zones={
        "d0": {"a": ZoneState(color=RGB(1, 2, 3), enabled=True)},
        "d1": {"a": ZoneState(color=RGB(4, 5, 6), enabled=True)},
    })


def _configure(env, *devices: FakeDevice) -> None:
    env["settings"]["startup_preset"] = "Day"
    env["presets"]["Day"] = _preset()
    env["devices"] = list(devices)


@pytest.mark.parametrize("settings", [{}, {"startup_preset": None}, {"startup_preset": ""}])
def test_no_startup_preset_is_noop_success(env, settings):
    env["settings"] = settings
    assert main.run_apply_quit() == main.EXIT_OK == 0
    assert env["detected"] == 0


@pytest.mark.parametrize("name", ["Gone", 5, "../x"])
def test_missing_or_unreadable_preset(env, name):
    env["settings"]["startup_preset"] = name
    assert main.run_apply_quit() == main.EXIT_PRESET_UNAVAILABLE == 3
    assert env["detected"] == 0


def test_all_devices_written(env):
    d0, d1 = FakeDevice("d0"), FakeDevice("d1")
    _configure(env, d0, d1)
    assert main.run_apply_quit() == 0
    # Forced static, preset colors, then everything released.
    assert d0.calls == [({"a": RGB(1, 2, 3)}, "static", 4)]
    assert d1.calls == [({"a": RGB(4, 5, 6)}, "static", 4)]
    assert d0.closed == d1.closed == 1
    assert env["backend"].closes == 1


def test_no_device_detected(env):
    _configure(env)
    assert main.run_apply_quit() == main.EXIT_NO_DEVICE == 2
    assert env["backend"].closes == 1


def test_every_write_failed(env, caplog):
    caplog.set_level(logging.WARNING)
    _configure(env, FakeDevice("d0", fail=True), FakeDevice("d1", fail=True))
    assert main.run_apply_quit() == 2
    main_warnings = [r for r in caplog.records
                     if r.name == main.log.name and "not written" in r.getMessage()]
    assert len(main_warnings) == 2


def test_partial_failure(env, caplog):
    caplog.set_level(logging.WARNING)
    _configure(env, FakeDevice("d0"), FakeDevice("d1", fail=True))
    assert main.run_apply_quit() == main.EXIT_PARTIAL == 4
    msgs = [r.getMessage() for r in caplog.records if r.name == main.log.name]
    assert any("d1" in m and "unreachable" in m for m in msgs)
    assert not any("d0" in m for m in msgs)


def test_inventory_closed_when_engine_construction_fails(env, monkeypatch):
    dev = FakeDevice("d0")
    _configure(env, dev)

    def broken(*args, **kwargs):
        raise RuntimeError("engine init failed")

    monkeypatch.setattr(main, "Engine", broken)
    with pytest.raises(RuntimeError):
        main.run_apply_quit()
    assert dev.closed == 1 and env["backend"].closes == 1


@pytest.mark.skipif(os.name == "nt", reason="Windows path needs the session guard")
def test_main_returns_apply_quit_code(env):
    _configure(env, FakeDevice("d0"), FakeDevice("d1", fail=True))
    assert main.main(["--apply-quit"]) == 4


# --- D2: only devices the preset names are written ---------------------------------

def test_preset_naming_no_detected_device_writes_nothing(env, caplog):
    caplog.set_level(logging.WARNING)
    env["settings"]["startup_preset"] = "Off"
    env["presets"]["Off"] = Preset(name="Off", mode="static", speed=5, zones={
        "polychrome-usb": {"z3": ZoneState(color=RGB(0, 0, 0), enabled=True)},
    })
    gpu = FakeDevice("asrock-gpu")
    env["devices"] = [gpu]
    assert main.run_apply_quit() == main.EXIT_NO_DEVICE
    assert gpu.calls == []  # no default white pushed to an unlisted device
    assert gpu.closed == 1 and env["backend"].closes == 1
    assert any("names none" in r.getMessage() for r in caplog.records
               if r.name == main.log.name and r.levelno == logging.WARNING)


def test_unlisted_device_neither_written_nor_counted(env):
    events: list[str] = []

    class Dev(FakeDevice):
        def close(self):
            super().close()
            events.append(self.id)

    class Backend(FakeBackend):
        def close(self):
            super().close()
            events.append("backend")

    d0, extra = Dev("d0"), Dev("extra", fail=True)
    env["backend"] = Backend()
    env["settings"]["startup_preset"] = "Day"
    env["presets"]["Day"] = Preset(name="Day", mode="breathing", speed=4, zones={
        "d0": {"a": ZoneState(color=RGB(1, 2, 3), enabled=True)},
    })
    env["devices"] = [d0, extra]
    # `extra` would fail if written; it is not in the preset, so the run is a success.
    assert main.run_apply_quit() == main.EXIT_OK
    assert d0.calls == [({"a": RGB(1, 2, 3)}, "static", 4)]
    assert extra.calls == []
    # Every device closed once, all before the transports.
    assert sorted(events[:2]) == ["d0", "extra"] and events[2:] == ["backend"]


def test_partial_counts_only_listed_devices(env):
    _configure(env, FakeDevice("d0"), FakeDevice("d1", fail=True), FakeDevice("d2"))
    assert main.run_apply_quit() == main.EXIT_PARTIAL
    assert env["devices"][2].calls == []


def test_gui_engine_still_drives_every_device(env):
    d0, d1 = FakeDevice("d0"), FakeDevice("d1")
    env["devices"] = [d0, d1]
    engine = main._open_engine()
    try:
        assert engine.devices == [d0, d1]
    finally:
        engine.close()
    assert d0.closed == d1.closed == 1 and env["backend"].closes == 1


# --- only the zones the preset lists are written ------------------------------------

def test_apply_quit_writes_only_listed_zones(env):
    dev = FakeDevice("d", keys=("a", "b"))
    env["settings"]["startup_preset"] = "Day"
    env["presets"]["Day"] = Preset(name="Day", mode="breathing", speed=4, zones={
        "d": {"a": ZoneState(color=RGB(1, 2, 3), enabled=True)},
    })
    env["devices"] = [dev]
    assert main.run_apply_quit() == main.EXIT_OK
    # One transaction carrying only the listed zone: `b` never gets default white.
    assert dev.calls == [({"a": RGB(1, 2, 3)}, "static", 4)]
    assert all("b" not in colors for colors, _, _ in dev.calls)
    assert dev.closed == 1 and env["backend"].closes == 1


def test_listed_disabled_zone_written_black_unlisted_untouched(env):
    dev = FakeDevice("d", keys=("a", "b", "c"))
    env["settings"]["startup_preset"] = "Day"
    env["presets"]["Day"] = Preset(name="Day", mode="static", speed=5, zones={
        "d": {"a": ZoneState(color=RGB(9, 9, 9), enabled=True),
              "c": ZoneState(color=RGB(7, 7, 7), enabled=False)},
    })
    env["devices"] = [dev]
    assert main.run_apply_quit() == main.EXIT_OK
    assert dev.calls == [({"a": RGB(9, 9, 9), "c": RGB(0, 0, 0)}, "static", 5)]


def test_listed_zones_matching_none_of_device_is_uncovered(env, caplog):
    caplog.set_level(logging.WARNING)
    dev = FakeDevice("d", keys=("a", "b"))
    env["settings"]["startup_preset"] = "Day"
    env["presets"]["Day"] = Preset(name="Day", mode="static", speed=5, zones={
        "d": {"ghost": ZoneState(color=RGB(1, 2, 3), enabled=True)},
    })
    env["devices"] = [dev]
    assert main.run_apply_quit() == main.EXIT_NO_DEVICE
    assert dev.calls == []
    assert dev.closed == 1 and env["backend"].closes == 1
    assert any("names none" in r.getMessage() for r in caplog.records
               if r.name == main.log.name and r.levelno == logging.WARNING)


def test_device_with_no_matching_listed_zone_not_counted(env):
    # `d1` is named but none of its zones are listed; it would fail if written.
    d0, d1 = FakeDevice("d0"), FakeDevice("d1", fail=True, keys=("x",))
    _configure(env, d0, d1)
    assert main.run_apply_quit() == main.EXIT_OK
    assert d0.calls == [({"a": RGB(1, 2, 3)}, "static", 4)]
    assert d1.calls == []
    assert d0.closed == d1.closed == 1


def test_docstring_documents_listed_zones_and_ignored_devices():
    doc = " ".join(main.__doc__.split())
    assert "named devices that were not detected are ignored" in doc
    assert "Only the zones the preset lists are written" in doc


# --- D3/D18: second-instance launches on Windows (faked) --------------------------

@pytest.fixture
def windows(monkeypatch):
    """Fake shell32 + session guard so `_run_windows` runs hardware-free anywhere."""
    try:
        import ctypes.wintypes  # noqa: F401  (needed by _run_windows; absent on some builds)
    except Exception as e:  # pragma: no cover - platform dependent
        pytest.skip(f"ctypes.wintypes unavailable: {e}")

    state = {"primary": True, "shows": 0, "guards": 0, "relaunch": []}

    class Instance:
        def __enter__(self):
            state["guards"] += 1
            return self

        def __exit__(self, *exc):
            return False

        @property
        def primary(self):
            return state["primary"]

        def request_show(self):
            state["shows"] += 1

        def take_show_request(self):
            return False

    def is_admin():
        return True

    def shell_execute(*args):
        state["relaunch"].append(args)
        return 42

    shell = types.SimpleNamespace(IsUserAnAdmin=is_admin, ShellExecuteW=shell_execute)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: shell, raising=False)
    monkeypatch.setitem(sys.modules, "rgbctl.instance",
                        types.SimpleNamespace(WindowsInstance=Instance))
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(main, "run_gui", lambda *a, **kw: pytest.fail("GUI launched"))
    return state


def _args(**kw) -> argparse.Namespace:
    base = {"apply_quit": False, "minimized": False, "verbose": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_second_instance_apply_quit_reports_busy(env, windows, caplog):
    caplog.set_level(logging.WARNING)
    windows["primary"] = False
    dev = FakeDevice("d0")
    _configure(env, dev)
    assert main._run_windows(_args(apply_quit=True)) == main.EXIT_BUSY == 5
    assert env["detected"] == 0 and dev.calls == []
    assert windows["shows"] == 0 and windows["relaunch"] == []
    assert any("another" in r.getMessage() for r in caplog.records
               if r.name == main.log.name and r.levelno == logging.WARNING)


@pytest.mark.parametrize("minimized, shows", [(False, 1), (True, 0)])
def test_second_instance_plain_launch_still_ok(env, windows, minimized, shows):
    windows["primary"] = False
    assert main._run_windows(_args(minimized=minimized)) == main.EXIT_OK
    assert windows["shows"] == shows and env["detected"] == 0


def test_primary_apply_quit_runs_preset(env, windows):
    dev = FakeDevice("d0")
    _configure(env, dev)
    env["presets"]["Day"].zones.pop("d1")
    assert main._run_windows(_args(apply_quit=True)) == main.EXIT_OK
    assert dev.calls == [({"a": RGB(1, 2, 3)}, "static", 4)]


def test_exit_codes_are_distinct_and_documented():
    codes = [main.EXIT_OK, main.EXIT_START_FAILED, main.EXIT_NO_DEVICE,
             main.EXIT_PRESET_UNAVAILABLE, main.EXIT_PARTIAL, main.EXIT_BUSY]
    assert len(set(codes)) == len(codes)
    for code in codes:
        assert f"\n  {code}  " in main.__doc__

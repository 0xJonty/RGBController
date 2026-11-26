"""Engine write batching, diffing, cadence, native effects and failure reporting.

Hardware-free: recording fake devices and a simulated clock. Nothing here touches a
real backend or transport.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

from rgbctl.core.color import BLACK, RGB, Calibration
from rgbctl.core.device import DeviceWriteError, Zone
from rgbctl.core.engine import Engine
from rgbctl.core.presets import Preset, ZoneState

RED, GREEN, BLUE = RGB(255, 0, 0), RGB(0, 255, 0), RGB(0, 0, 255)
WHITE = RGB(255, 255, 255)
PERIOD = 1 / 30


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class RecordingDevice:
    """Records every apply(); optionally costs simulated time or fails."""

    def __init__(self, id: str, keys: list[str], *, native: frozenset[str] = frozenset(),
                 clock: FakeClock | None = None, cost=0.0):
        self.id = id
        self.name = id
        self.bus = "fake"
        self.zones = [Zone(k, k) for k in keys]
        self.calibration = Calibration()
        self.native_modes = native
        self.calls: list[tuple[dict[str, RGB], str, int]] = []
        self.starts: list[float] = []
        self.fail = False
        self.fail_zones: set[str] = set()  # these zones fail, named in failed_zones
        self.closed = 0
        self._clock = clock
        self._cost = cost  # float, or callable(call_index) -> float

    def apply(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        if self._clock is not None:
            self.starts.append(self._clock.t)
            cost = self._cost(len(self.calls)) if callable(self._cost) else self._cost
            self._clock.t += cost
        self.calls.append((dict(zone_colors), mode, speed))
        if self.fail:
            raise DeviceWriteError(f"{self.id}: zone write failed")
        dead = self.fail_zones & zone_colors.keys()
        if dead:
            raise DeviceWriteError(f"{self.id}: {sorted(dead)} failed", failed_zones=dead)

    def close(self) -> None:
        self.closed += 1


def run_frames(engine: Engine, clock: FakeClock, mode: str, n: int,
               on_wait=None, speed: int | None = None) -> list[float]:
    """Run exactly `n` animation ticks on simulated time; returns the wait timeouts."""
    waits: list[float] = []
    done = threading.Event()

    def wait(timeout: float) -> bool:
        waits.append(timeout)
        clock.t += timeout
        if on_wait is not None:
            on_wait(len(waits))
        if len(waits) >= n:
            done.set()
            return True
        return False

    engine._wait = wait
    engine.set_mode(mode, speed)
    assert done.wait(5), "animation loop did not finish"
    engine.stop()
    return waits


def sim_engine(*devices: RecordingDevice, clock: FakeClock) -> Engine:
    return Engine(list(devices), clock=clock)


# --- finding 7: batching and diffing -------------------------------------------------

@pytest.fixture
def rig():
    mobo = RecordingDevice("mobo", [f"z{i}" for i in range(6)])
    gpu = RecordingDevice("gpu", ["top", "fan"])
    engine = Engine([mobo, gpu])
    engine.start()
    mobo.calls.clear()
    gpu.calls.clear()
    return engine, mobo, gpu


def test_start_is_forced_full_write():
    mobo = RecordingDevice("mobo", ["a", "b"])
    engine = Engine([mobo])
    assert engine.start() == {"mobo": None}
    assert mobo.calls == [({"a": RGB(255, 255, 255), "b": RGB(255, 255, 255)}, "static", 5)]


def test_six_zones_one_write_to_that_device_only(rig):
    engine, mobo, gpu = rig
    engine.set_zone_colors("mobo", {f"z{i}": RGB(i, 0, 0) for i in range(6)})
    assert len(mobo.calls) == 1
    colors, mode, _ = mobo.calls[0]
    assert colors == {f"z{i}": RGB(i, 0, 0) for i in range(6)}
    assert list(colors) == [f"z{i}" for i in range(6)]  # device zone order kept
    assert mode == "static"
    assert gpu.calls == []


def test_same_colors_again_writes_nothing(rig):
    engine, mobo, gpu = rig
    colors = {f"z{i}": RED for i in range(6)}
    engine.set_zone_colors("mobo", colors)
    engine.set_zone_colors("mobo", colors)
    engine.set_zone_color("mobo", "z0", RED)
    assert len(mobo.calls) == 1
    assert gpu.calls == []


def test_only_changed_zones_are_sent(rig):
    engine, mobo, _ = rig
    engine.set_zone_colors("mobo", {"z0": RED, "z1": GREEN, "z2": RGB(255, 255, 255)})
    assert mobo.calls == [({"z0": RED, "z1": GREEN}, "static", 5)]


def test_toggle_enabled_writes_one_zone(rig):
    engine, mobo, gpu = rig
    engine.set_zone_color("mobo", "z3", BLUE)
    mobo.calls.clear()
    engine.set_zone_enabled("mobo", "z3", False)
    assert mobo.calls == [({"z3": BLACK}, "static", 5)]
    engine.set_zone_enabled("mobo", "z3", False)
    assert len(mobo.calls) == 1
    engine.set_zone_enabled("mobo", "z3", True)
    assert mobo.calls[-1] == ({"z3": BLUE}, "static", 5)
    assert gpu.calls == []


def test_disabled_zone_color_change_is_no_write(rig):
    engine, mobo, _ = rig
    engine.set_zone_enabled("mobo", "z0", False)
    mobo.calls.clear()
    engine.set_zone_color("mobo", "z0", RED)  # output stays black
    assert mobo.calls == []
    assert engine.base["mobo"]["z0"] == RED


def test_failed_write_is_retried(rig):
    engine, mobo, _ = rig
    mobo.fail = True
    engine.set_zone_color("mobo", "z0", RED)
    assert "mobo" in engine.failures()
    mobo.fail = False
    # Same color again: nothing changed in state, but the attempted zone is resent.
    engine.set_zone_color("mobo", "z0", RED)
    assert mobo.calls[-1] == ({"z0": RED}, "static", 5)
    assert engine.failures() == {}
    engine.set_zone_color("mobo", "z0", RED)
    assert len(mobo.calls) == 2


def test_failed_zone_resent_with_next_change(rig):
    engine, mobo, _ = rig
    mobo.fail = True
    engine.set_zone_color("mobo", "z0", RED)
    mobo.fail = False
    engine.set_zone_color("mobo", "z1", GREEN)
    assert mobo.calls[-1][0] == {"z0": RED, "z1": GREEN}


def test_apply_once_force_and_diff(rig):
    engine, mobo, gpu = rig
    assert engine.apply_once(force=False) == {"mobo": None, "gpu": None}
    assert mobo.calls == [] and gpu.calls == []
    engine.apply_once()
    assert len(mobo.calls[0][0]) == 6 and len(gpu.calls[0][0]) == 2


def test_static_speed_drag_writes_nothing_then_colour_is_incremental(rig):
    # D8: static output ignores speed; a slider drag must not rewrite the rig.
    engine, mobo, gpu = rig
    for s in range(1, 11):
        engine.set_mode("static", speed=s)
    assert mobo.calls == [] and gpu.calls == []
    assert engine.speed == 10 and engine.mode == "static"
    assert engine._thread is None
    engine.set_zone_color("mobo", "z0", RED)
    assert mobo.calls == [({"z0": RED}, "static", 10)]
    assert gpu.calls == []


def test_static_speed_is_snapshotted(rig):
    engine, _, _ = rig
    engine.set_mode("static", speed=9)
    assert engine.snapshot_preset("p").speed == 9


def test_animated_speed_change_restarts_with_new_speed():
    clock = FakeClock()
    native = RecordingDevice("nat", ["a", "b"], native=frozenset({"breathing"}))
    soft = RecordingDevice("soft", ["x"])
    engine = sim_engine(native, soft, clock=clock)
    run_frames(engine, clock, "breathing", 3)
    native.calls.clear()
    soft.calls.clear()
    run_frames(engine, clock, "breathing", 3, speed=8)
    # Native effect re-sent in full at the new speed; software frames use it too.
    assert native.calls == [({"a": WHITE, "b": WHITE}, "breathing", 8)]
    assert len(soft.calls) == 3 and {c[2] for c in soft.calls} == {8}


def test_unknown_zone_rejected_without_partial_update(rig):
    engine, mobo, _ = rig
    with pytest.raises(KeyError):
        engine.set_zone_colors("mobo", {"z0": RED, "nope": RED})
    assert engine.base["mobo"]["z0"] != RED
    assert mobo.calls == []


def test_apply_preset_returns_results_and_keeps_semantics(rig):
    engine, mobo, gpu = rig
    gpu.fail = True
    preset = Preset(name="p", mode="static", speed=3, zones={
        "mobo": {"z0": ZoneState(color=RED, enabled=False),
                 "ghost": ZoneState(color=BLUE, enabled=True)},
        "absent-device": {"x": ZoneState(color=BLUE, enabled=True)},
    })
    results = engine.apply_preset(preset)
    assert results["mobo"] is None
    assert isinstance(results["gpu"], DeviceWriteError)
    assert engine.base["mobo"]["z0"] == RED and engine.enabled["mobo"]["z0"] is False
    assert "ghost" not in engine.base["mobo"]
    assert mobo.calls[-1][0]["z0"] == BLACK and len(mobo.calls[-1][0]) == 6


def test_apply_preset_animated_returns_empty():
    clock = FakeClock()
    dev = RecordingDevice("d", ["a"])
    engine = Engine([dev], clock=clock, wait=lambda timeout: True)
    assert engine.apply_preset(Preset(name="p", mode="breathing")) == {}
    engine.stop()


def test_writes_are_serialised_across_threads():
    # The Tk thread (apply_once) and the animation thread must never overlap a write.
    overlaps = []
    writers = set()
    busy = threading.Lock()

    class Slow(RecordingDevice):
        def apply(self, zone_colors, mode, speed):
            if not busy.acquire(blocking=False):
                overlaps.append(1)
                return
            try:
                writers.add(threading.current_thread().name)
                time.sleep(0.0005)
                super().apply(zone_colors, mode, speed)
            finally:
                busy.release()

    dev = Slow("d", ["a", "b"])
    engine = Engine([dev], frame_hz=1000)
    engine.set_mode("breathing")
    for _ in range(30):
        engine.apply_once()
        time.sleep(0.0002)
    time.sleep(0.02)
    engine.close()
    assert overlaps == []
    assert writers == {"MainThread", "rgbctl-effects"}


# --- zone-filtered forced writes (--apply-quit) ----------------------------------------

def test_apply_once_zone_filter_writes_only_listed_zones():
    dev = RecordingDevice("d", ["a", "b"])
    other = RecordingDevice("o", ["x"])
    engine = Engine([dev, other])
    assert engine.apply_once(zones={"d": {"a"}, "o": {"ghost"}, "absent": {"z"}}) \
        == {"d": None}
    assert dev.calls == [({"a": WHITE}, "static", 5)]
    assert other.calls == []  # none of its zones listed: not written, not reported


def test_filtered_write_leaves_skipped_zones_unrecorded():
    dev = RecordingDevice("d", ["a", "b"])
    engine = Engine([dev])
    engine.apply_once(zones={"d": ["a"]})
    dev.calls.clear()
    # `b` was never written, so the next incremental pass sends it (and only it).
    assert engine.apply_once(force=False) == {"d": None}
    assert dev.calls == [({"b": WHITE}, "static", 5)]


def test_filtered_forced_write_forgets_prior_record_of_skipped_zones():
    dev = RecordingDevice("d", ["a", "b"])
    engine = Engine([dev])
    engine.start()  # both zones recorded
    engine.apply_once(zones={"d": {"a"}})
    dev.calls.clear()
    engine.apply_once(force=False)
    assert dev.calls == [({"b": WHITE}, "static", 5)]


def test_unfiltered_forced_write_record_unchanged():
    dev = RecordingDevice("d", ["a", "b"])
    engine = Engine([dev])
    engine.apply_once()
    dev.calls.clear()
    assert engine.apply_once(force=False) == {"d": None}
    assert dev.calls == []


def test_apply_preset_listed_zones_only():
    mobo = RecordingDevice("mobo", ["z0", "z1", "z2"])
    gpu = RecordingDevice("gpu", ["top", "fan"])
    engine = Engine([mobo, gpu])
    preset = Preset(name="p", mode="static", speed=3, zones={
        "mobo": {"z0": ZoneState(color=RED, enabled=True),
                 "z2": ZoneState(color=GREEN, enabled=False),
                 "ghost": ZoneState(color=BLUE, enabled=True)},
        "gpu": {"nope": ZoneState(color=BLUE, enabled=True)},
    })
    assert engine.apply_preset(preset, listed_zones_only=True) == {"mobo": None}
    assert mobo.calls == [({"z0": RED, "z2": BLACK}, "static", 3)]
    assert gpu.calls == []
    assert engine.base["mobo"]["z1"] == WHITE  # unlisted zone keeps its base


def test_apply_preset_listed_zones_only_rejects_animated():
    dev = RecordingDevice("d", ["a"])
    engine = Engine([dev])
    with pytest.raises(ValueError):
        engine.apply_preset(Preset(name="p", mode="breathing"), listed_zones_only=True)
    assert engine.mode == "static" and engine._thread is None and dev.calls == []


def test_apply_preset_default_still_writes_every_zone():
    dev = RecordingDevice("d", ["a", "b"])
    engine = Engine([dev])
    preset = Preset(name="p", mode="static", speed=5, zones={
        "d": {"a": ZoneState(color=RED, enabled=True)},
    })
    assert engine.apply_preset(preset) == {"d": None}
    assert dev.calls == [({"a": RED, "b": WHITE}, "static", 5)]


# --- finding 8: cadence and native effects --------------------------------------------

def test_native_device_written_only_on_state_change():
    clock = FakeClock()
    native = RecordingDevice("nat", ["a", "b"], native=frozenset({"breathing"}))
    soft = RecordingDevice("soft", ["x"])
    engine = sim_engine(native, soft, clock=clock)
    engine.set_zone_color("nat", "a", RED)
    native.calls.clear()
    soft.calls.clear()

    run_frames(engine, clock, "breathing", 10)
    assert native.calls == [({"a": RED, "b": RGB(255, 255, 255)}, "breathing", 5)]
    assert len(soft.calls) == 10

    native.calls.clear()
    soft.calls.clear()

    def change(n):
        if n == 4:
            engine.set_zone_color("nat", "b", GREEN)

    run_frames(engine, clock, "breathing", 10, on_wait=change)
    # set_mode re-sends everything once (forced), then exactly one write for the change.
    assert len(native.calls) == 2
    assert native.calls[1] == ({"b": GREEN}, "breathing", 5)
    assert len(soft.calls) == 10


def test_native_device_masks_disabled_zones():
    clock = FakeClock()
    native = RecordingDevice("nat", ["a", "b"], native=frozenset({"cycle"}))
    engine = sim_engine(native, clock=clock)
    engine.set_zone_enabled("nat", "b", False)
    native.calls.clear()
    run_frames(engine, clock, "cycle", 5)
    assert native.calls == [({"a": RGB(255, 255, 255), "b": BLACK}, "cycle", 5)]


def test_mode_not_native_gets_software_frames():
    clock = FakeClock()
    dev = RecordingDevice("d", ["a"], native=frozenset({"cycle"}))
    engine = sim_engine(dev, clock=clock)
    run_frames(engine, clock, "strobe", 6)
    assert len(dev.calls) == 6
    assert {c[1] for c in dev.calls} == {"strobe"}


def test_frame_cadence_absorbs_device_write_time():
    clock = FakeClock()
    dev = RecordingDevice("gpu", ["top", "fan"], clock=clock, cost=0.020)
    engine = sim_engine(dev, clock=clock)
    run_frames(engine, clock, "breathing", 8)
    gaps = [b - a for a, b in zip(dev.starts, dev.starts[1:])]
    assert len(gaps) == 7
    assert gaps == pytest.approx([PERIOD] * 7)


def test_stall_resynchronises_instead_of_bursting():
    clock = FakeClock()
    # First write stalls for 0.5 s (~15 periods); later writes are quick.
    dev = RecordingDevice("d", ["a"], clock=clock,
                          cost=lambda i: 0.5 if i == 0 else 0.001)
    engine = sim_engine(dev, clock=clock)
    run_frames(engine, clock, "breathing", 5)
    s = dev.starts
    assert s[1] == pytest.approx(0.5)  # one frame right after the stall...
    gaps = [b - a for a, b in zip(s[1:], s[2:])]
    assert gaps == pytest.approx([PERIOD] * 3)  # ...then back on cadence, no burst


def test_slow_device_runs_back_to_back_not_faster():
    clock = FakeClock()
    dev = RecordingDevice("d", ["a"], clock=clock, cost=0.05)
    engine = sim_engine(dev, clock=clock)
    run_frames(engine, clock, "breathing", 6)
    gaps = [b - a for a, b in zip(dev.starts, dev.starts[1:])]
    assert gaps == pytest.approx([0.05] * 5)  # back to back: no added sleep, no burst


# --- finding 9: outcomes ---------------------------------------------------------------

def test_animation_failure_recorded_and_warned_once(caplog):
    caplog.set_level(logging.INFO, logger="rgbctl.engine")
    clock = FakeClock()
    bad = RecordingDevice("bad", ["a"])
    good = RecordingDevice("good", ["a"])
    bad.fail = True
    engine = sim_engine(bad, good, clock=clock)
    run_frames(engine, clock, "breathing", 10)
    assert len(bad.calls) == 10 and len(good.calls) == 10  # one failure doesn't stop others
    assert engine.failures() == {"bad": "bad: zone write failed"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_warning_rearmed_by_new_state_and_info_on_recovery(caplog):
    caplog.set_level(logging.INFO, logger="rgbctl.engine")
    dev = RecordingDevice("d", ["a"])
    engine = Engine([dev])
    dev.fail = True
    engine.apply_once()
    engine.apply_once()
    assert _count(caplog, logging.WARNING) == 1

    engine.set_zone_color("d", "a", RED)  # new requested state re-arms
    assert _count(caplog, logging.WARNING) == 2

    dev.fail = False
    assert engine.apply_once() == {"d": None}
    assert engine.failures() == {}
    assert any("recovered" in r.getMessage() for r in caplog.records
               if r.levelno == logging.INFO)


def test_changed_error_message_updates_failure_silently(caplog):
    # D1: a new message in the same generation is recorded, not warned again.
    caplog.set_level(logging.WARNING, logger="rgbctl.engine")
    calls = []

    class Flaky(RecordingDevice):
        def apply(self, zone_colors, mode, speed):
            calls.append(1)
            raise OSError(f"error {len(calls)}")

    engine = Engine([Flaky("d", ["a"])])
    engine.apply_once()
    engine.apply_once()
    assert _count(caplog, logging.WARNING) == 1
    assert engine.failures() == {"d": "error 2"}
    engine.set_zone_color("d", "a", RED)  # new requested state re-arms
    assert _count(caplog, logging.WARNING) == 2
    assert engine.failures() == {"d": "error 3"}


class Cycling(RecordingDevice):
    """apply() outcome cycles through `script`: None succeeds, a str raises it."""

    def __init__(self, id: str, keys: list[str], script: list[str | None]):
        super().__init__(id, keys)
        self.script = script

    def apply(self, zone_colors, mode, speed):
        self.calls.append((dict(zone_colors), mode, speed))
        msg = self.script[(len(self.calls) - 1) % len(self.script)]
        if msg is not None:
            raise DeviceWriteError(msg)


def _recoveries(caplog) -> int:
    return sum(1 for r in caplog.records
               if r.levelno == logging.INFO and "recovered" in r.getMessage())


def test_alternating_fail_success_warns_once_per_generation(caplog):
    caplog.set_level(logging.INFO, logger="rgbctl.engine")
    clock = FakeClock()
    dev = Cycling("ram", ["leds"], ["SMBus NACK", None])
    engine = sim_engine(dev, clock=clock)
    run_frames(engine, clock, "breathing", 30)
    assert len(dev.calls) == 30
    assert _count(caplog, logging.WARNING) == 1
    assert _recoveries(caplog) == 1
    assert engine.failures() == {}  # last frame (even call) succeeded

    run_frames(engine, clock, "breathing", 30)  # set_mode: a new generation
    assert _count(caplog, logging.WARNING) == 2
    assert _recoveries(caplog) == 2


def test_alternating_messages_warn_once_and_keep_latest(caplog):
    caplog.set_level(logging.INFO, logger="rgbctl.engine")
    clock = FakeClock()
    dev = Cycling("gpu", ["top", "fan"], ["top (channel 6) failed", "fan (channel 7) failed"])
    engine = sim_engine(dev, clock=clock)
    run_frames(engine, clock, "breathing", 30)
    assert _count(caplog, logging.WARNING) == 1
    assert _recoveries(caplog) == 0
    assert engine.failures() == {"gpu": "fan (channel 7) failed"}


# --- D14: failed_zones narrows what is resent ---------------------------------------

def test_native_device_resends_only_the_failed_zone():
    clock = FakeClock()
    native = RecordingDevice("nat", ["a", "b", "c"], native=frozenset({"breathing"}))
    native.fail_zones = {"b"}
    soft = RecordingDevice("soft", ["x", "y"])
    engine = sim_engine(native, soft, clock=clock)
    run_frames(engine, clock, "breathing", 6)
    assert native.calls[0] == ({"a": WHITE, "b": WHITE, "c": WHITE}, "breathing", 5)
    assert native.calls[1:] == [({"b": WHITE}, "breathing", 5)] * 5
    # Software device unaffected: a full frame every tick.
    assert len(soft.calls) == 6 and all(set(c[0]) == {"x", "y"} for c in soft.calls)
    assert "nat" in engine.failures()

    native.fail_zones = set()  # zone recovers: one resend, then quiet
    native.calls.clear()
    run_frames(engine, clock, "breathing", 4)
    assert len(native.calls) == 1 and engine.failures() == {}


def test_static_incremental_write_resends_only_failed_zone(rig):
    engine, mobo, _ = rig
    mobo.fail_zones = {"z1"}
    engine.apply_once()  # forced full write; z1 fails
    assert len(mobo.calls[-1][0]) == 6
    engine.set_zone_color("mobo", "z2", GREEN)
    assert mobo.calls[-1] == ({"z1": WHITE, "z2": GREEN}, "static", 5)
    engine.set_zone_color("mobo", "z2", GREEN)  # no change: retries z1 only
    assert mobo.calls[-1] == ({"z1": WHITE}, "static", 5)


@pytest.mark.parametrize("err", [
    DeviceWriteError("unknown"),
    DeviceWriteError("names nothing attempted", failed_zones={"ghost"}),
    OSError("ctypes boom"),
])
def test_unattributed_failure_forgets_every_attempted_zone(rig, err):
    engine, mobo, _ = rig

    def boom(zone_colors, mode, speed):
        mobo.calls.append((dict(zone_colors), mode, speed))
        raise err

    mobo.apply = boom
    engine.set_zone_colors("mobo", {"z0": RED, "z1": GREEN})
    del mobo.apply  # back to the recording apply
    engine.set_zone_color("mobo", "z2", BLUE)
    assert mobo.calls[-1] == ({"z0": RED, "z1": GREEN, "z2": BLUE}, "static", 5)


def test_failures_snapshot_is_a_copy():
    dev = RecordingDevice("d", ["a"])
    dev.fail = True
    engine = Engine([dev])
    engine.apply_once()
    snap = engine.failures()
    snap.clear()
    assert "d" in engine.failures()


# --- finding 6: ownership ----------------------------------------------------------------

class Owner:
    def __init__(self, events: list[str]):
        self.events = events

    def close(self) -> None:
        self.events.append("owner")


def test_close_order_and_idempotence():
    events: list[str] = []

    class Dev(RecordingDevice):
        def close(self):
            events.append(self.id)

    engine = Engine([Dev("a", ["z"]), Dev("b", ["z"])], owner=Owner(events))
    engine.close()
    engine.close()
    assert events == ["a", "b", "owner"]


def test_close_tolerates_failing_device_close():
    events: list[str] = []

    class Bad(RecordingDevice):
        def close(self):
            raise OSError("handle gone")

    good = RecordingDevice("g", ["z"])
    engine = Engine([Bad("b", ["z"]), good], owner=Owner(events))
    engine.close()
    assert good.closed == 1 and events == ["owner"]


def test_close_stops_loop_and_blocks_later_writes():
    dev = RecordingDevice("d", ["a"])
    engine = Engine([dev], frame_hz=1000)
    engine.set_mode("breathing")
    engine.close()
    n = len(dev.calls)
    time.sleep(0.01)
    engine.set_mode("static")
    engine.set_zone_color("d", "a", RED)
    assert engine.apply_once() == {}
    assert len(dev.calls) == n
    assert engine._thread is None


def _count(caplog, level: int) -> int:
    return sum(1 for r in caplog.records if r.levelno == level)

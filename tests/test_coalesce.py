"""Picker-drag coalescing: many UI updates -> one hardware write per device."""

import logging

from rgbctl.core.color import RGB
from rgbctl.ui.coalesce import Coalescer

RED, GREEN, BLUE = RGB(255, 0, 0), RGB(0, 255, 0), RGB(0, 0, 255)


class FakeScheduler:
    """Stands in for root.after/after_cancel; timers fire only when told to."""

    def __init__(self):
        self.timers: dict[int, tuple[int, object]] = {}
        self.scheduled = 0
        self._next = 0

    def after(self, ms, fn):
        self._next += 1
        self.timers[self._next] = (ms, fn)
        self.scheduled += 1
        return self._next

    def cancel(self, token):
        del self.timers[token]  # KeyError on a double cancel or a fired timer

    def fire(self):
        due, self.timers = self.timers, {}
        for _ms, fn in due.values():
            fn()


def _make(flush=None, delay_ms=40):
    sched = FakeScheduler()
    writes = []
    c = Coalescer(flush or (lambda dev, colors: writes.append((dev, dict(colors)))),
                  sched.after, sched.cancel, delay_ms)
    return c, sched, writes


def test_drag_burst_becomes_one_write_with_the_latest_color():
    c, sched, writes = _make()
    for color in (RED, GREEN, BLUE) * 20:
        c.update("mobo", {"pcb": color, "pch": color})
    assert sched.scheduled == 1
    assert [ms for ms, _ in sched.timers.values()] == [40]
    assert writes == []
    sched.fire()
    assert writes == [("mobo", {"pcb": BLUE, "pch": BLUE})]
    assert c.pending == {}


def test_one_timer_serves_every_device_and_each_device_is_written_once():
    c, sched, writes = _make()
    c.update("mobo", {"pcb": RED})
    c.update("gpu", {"top": GREEN})
    c.update("mobo", {"pch": BLUE})
    assert sched.scheduled == 1
    sched.fire()
    assert sorted(writes) == [("gpu", {"top": GREEN}), ("mobo", {"pcb": RED, "pch": BLUE})]


def test_trailing_flush_after_a_write_rearms_the_timer():
    c, sched, writes = _make()
    c.update("gpu", {"top": RED})
    sched.fire()
    c.update("gpu", {"top": BLUE})
    assert sched.scheduled == 2
    sched.fire()
    assert writes == [("gpu", {"top": RED}), ("gpu", {"top": BLUE})]


def test_flush_now_writes_synchronously_and_cancels_the_timer():
    c, sched, writes = _make()
    c.update("gpu", {"fan": RED})
    c.update("gpu", {"fan": GREEN})
    c.flush_now()
    assert writes == [("gpu", {"fan": GREEN})]
    assert sched.timers == {}
    sched.fire()  # nothing left to fire
    c.flush_now()  # idempotent: no pending, no timer, no write
    assert writes == [("gpu", {"fan": GREEN})]


def test_discard_drops_stale_values_so_they_cannot_overwrite_a_preset():
    c, sched, writes = _make()
    c.update("gpu", {"fan": RED})
    c.discard()
    assert sched.timers == {}
    assert c.pending == {}
    sched.fire()
    c.flush_now()
    assert writes == []
    c.update("gpu", {"fan": BLUE})  # later drags still schedule normally
    sched.fire()
    assert writes == [("gpu", {"fan": BLUE})]


def test_empty_update_schedules_nothing():
    c, sched, writes = _make()
    c.update("gpu", {})
    assert sched.scheduled == 0
    assert c.pending == {}


def test_pending_is_a_copy():
    c, _sched, _writes = _make()
    c.update("gpu", {"fan": RED})
    c.pending["gpu"]["fan"] = BLUE
    assert c.pending == {"gpu": {"fan": RED}}


def test_one_failing_device_does_not_drop_the_others(caplog):
    writes = []

    def flush(dev, colors):
        if dev == "gpu":
            raise KeyError("gpu: unknown zones")
        writes.append((dev, dict(colors)))

    c, sched, _ = _make(flush)
    c.update("gpu", {"fan": RED})
    c.update("mobo", {"pcb": GREEN})
    with caplog.at_level(logging.ERROR, logger="rgbctl.ui.coalesce"):
        sched.fire()
    assert writes == [("mobo", {"pcb": GREEN})]
    assert "gpu" in caplog.text
    assert c.pending == {}

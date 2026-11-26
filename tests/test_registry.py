"""Transport ownership through detection and shutdown (finding 6). Fakes only."""

from __future__ import annotations

import logging

import pytest

from rgbctl.core import registry
from rgbctl.core.color import RGB
from rgbctl.core.device import BaseDevice, Zone
from rgbctl.core.engine import Engine


class FakeTransport:
    def __init__(self, events: list):
        self.events = events
        self.closes = 0

    def close(self) -> None:
        self.closes += 1
        self.events.append("transport")


class BorrowingDevice(BaseDevice):
    """Like two DIMMs on one PawnIO handle: uses the transport, never closes it."""

    def __init__(self, id: str, transport: FakeTransport, events: list):
        super().__init__(id, id, "SMBus", [Zone("a", "A")])
        self.transport = transport
        self.events = events

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        assert self.transport.closes == 0, "write after transport closed"

    def close(self) -> None:
        self.events.append(("device", self.id))


class SharedBackend:
    name = "shared"

    def __init__(self, events: list, *, devices: int = 2, raise_after_open=False):
        self.events = events
        self.n = devices
        self.raise_after_open = raise_after_open
        self.transport: FakeTransport | None = None
        self.close_calls = 0

    def detect(self):
        self.transport = FakeTransport(self.events)
        if self.raise_after_open:
            raise OSError("probe failed after open")
        return [BorrowingDevice(f"dimm{i}", self.transport, self.events) for i in range(self.n)]

    def close(self) -> None:
        self.close_calls += 1
        if self.transport is not None:
            self.transport.close()
            self.transport = None


class NoCloseBackend:
    name = "legacy"

    def detect(self):
        return []


class BadCloseBackend(SharedBackend):
    name = "bad-close"

    def close(self) -> None:
        raise OSError("close exploded")


def _use(monkeypatch, *backends):
    monkeypatch.setattr(registry, "_backends", lambda: list(backends))


def test_shared_transport_closed_once_after_both_devices(monkeypatch):
    events: list = []
    backend = SharedBackend(events)
    _use(monkeypatch, backend)
    inventory = registry.detect()
    assert [d.id for d in inventory.devices] == ["dimm0", "dimm1"]
    assert inventory.backends == [backend]
    assert events == []  # kept backend is not closed during detection

    engine = Engine(inventory.devices, owner=inventory)
    engine.start()
    engine.close()
    engine.close()
    inventory.close()
    assert events == [("device", "dimm0"), ("device", "dimm1"), "transport"]
    assert backend.close_calls == 1


def test_detect_raising_after_open_closes_backend(monkeypatch):
    events: list = []
    failing = SharedBackend(events, raise_after_open=True)
    good = SharedBackend(events, devices=1)
    _use(monkeypatch, failing, good)
    inventory = registry.detect()
    assert failing.close_calls == 1 and events == ["transport"]
    assert inventory.backends == [good]
    assert [d.id for d in inventory.devices] == ["dimm0"]


def test_backend_finding_nothing_is_closed(monkeypatch):
    events: list = []
    empty = SharedBackend(events, devices=0)
    _use(monkeypatch, empty)
    inventory = registry.detect()
    assert inventory.devices == [] and inventory.backends == []
    assert empty.close_calls == 1 and events == ["transport"]


def test_backend_without_close_is_tolerated(monkeypatch):
    _use(monkeypatch, NoCloseBackend())
    inventory = registry.detect()
    assert inventory.devices == []
    inventory.close()


def test_backend_close_error_is_logged_and_swallowed(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="rgbctl.registry")
    _use(monkeypatch, BadCloseBackend([], devices=0))
    assert registry.detect().devices == []
    assert any("close exploded" in r.getMessage() for r in caplog.records)


def test_inventory_close_is_idempotent(monkeypatch):
    backend = SharedBackend([])
    _use(monkeypatch, backend)
    inventory = registry.detect()
    inventory.close()
    inventory.close()
    assert backend.close_calls == 1


def test_inventory_close_continues_past_a_failing_backend(monkeypatch):
    events: list = []
    bad = BadCloseBackend(events, devices=1)
    good = SharedBackend(events, devices=1)
    _use(monkeypatch, bad, good)
    inventory = registry.detect()
    inventory.close()
    assert good.close_calls == 1


def test_mock_rig_detects_and_closes(monkeypatch):
    monkeypatch.setenv("RGBCTL_MOCK", "1")
    inventory = registry.detect()  # RGBCTL_MOCK=1 returns before any real backend import
    assert {d.id for d in inventory.devices} == {"mock-mobo", "mock-ram", "mock-gpu"}
    assert [b.name for b in inventory.backends] == ["mock"]
    engine = Engine(inventory.devices, owner=inventory)
    assert all(err is None for err in engine.start().values())
    engine.close()


def test_detect_interrupted_closes_kept_backends(monkeypatch):
    events: list = []
    kept = SharedBackend(events, devices=1)

    class Interrupting:
        name = "interrupt"

        def detect(self):
            raise KeyboardInterrupt

    _use(monkeypatch, kept, Interrupting())
    with pytest.raises(KeyboardInterrupt):
        registry.detect()
    assert kept.close_calls == 1

"""Device + Zone + Backend abstractions — the single interface every backend implements.

The whole point (less code): `registry.detect()`, the UI, the preset system, and the
effect engine all speak only this interface. Adding hardware = adding one Backend
subclass; nothing else changes.

Ownership: a Backend owns the transport it opens (ADL context, PawnIO handle, ...).
Devices borrow it. `registry.detect()` keeps every backend that produced a device so
shutdown can call `Backend.close()` exactly once, after every device is closed. A
backend that found nothing, or whose `detect()` raised, is closed at once.
"""

from __future__ import annotations

from typing import Protocol

from .color import RGB, Calibration


class DeviceWriteError(OSError):
    """A requested write did not fully reach the hardware.

    Backends make a best-effort pass over every requested zone, then raise this if
    any part failed, naming what failed. The engine catches it per device, records
    the outcome and reports it once per state change.

    `failed_zones` names the zone keys that did not reach the hardware. Empty means
    "unknown": the engine then treats every attempted zone as failed (as it does when
    no named key was attempted). When it names attempted zones, the engine records
    the other attempted zones as written, so one dead zone does not force every zone
    to be resent each frame.
    """

    def __init__(self, message: str, failed_zones: frozenset[str] | set[str] = frozenset()):
        super().__init__(message)
        self.failed_zones: frozenset[str] = frozenset(failed_zones)


class Zone:
    """A controllable RGB region of a device.

    `led_count` > 1 marks an addressable zone (e.g. AIO ARGB header / RAM strip).
    It is informational for now: every backend writes one colour per zone.
    """

    def __init__(self, key: str, name: str, led_count: int = 1):
        self.key = key
        self.name = name
        self.led_count = max(1, led_count)
        self.enabled = True
        self.color = RGB(255, 255, 255)


class Device(Protocol):
    """Hardware device exposing one or more zones.

    `apply()` is the only write path. Implementations MUST be idempotent. `zone_colors`
    may name a subset of the device's zones; write only those. When any requested
    zone could not be written, finish the remaining zones and then raise
    `DeviceWriteError` (other exceptions are also treated as a failed write).

    `native_modes` lists animated modes the device renders itself in hardware. For
    those modes the engine sends the *base* colors once per state change instead of a
    software frame every tick.
    """

    id: str
    name: str
    bus: str  # human label: "USB", "SMBus", "GPU I2C"
    zones: list[Zone]
    calibration: Calibration
    native_modes: frozenset[str]

    def apply(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        ...

    def close(self) -> None:
        ...


class Backend(Protocol):
    """Detects zero or more devices on one transport. `detect()` should not raise.

    `registry.detect()` catches any Exception from `detect()`, logs it and closes the
    backend, so a backend that fails part-way must release whatever it opened before
    re-raising (the shipped backends do) or leave it where `close()` can find it.

    `close()` releases the transport the backend opened. It must be idempotent and
    safe to call after a failed or partial `detect()`.
    """

    name: str

    def detect(self) -> list[Device]:
        ...

    def close(self) -> None:
        ...


class BaseDevice:
    """Common Device behaviour. Backends subclass and implement `_write`."""

    native_modes: frozenset[str] = frozenset()

    def __init__(self, id: str, name: str, bus: str, zones: list[Zone]):
        self.id = id
        self.name = name
        self.bus = bus
        self.zones = zones
        self.calibration = Calibration()

    def apply(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        # Calibrate just before the wire so effect math stays in clean color space.
        calibrated = {k: self.calibration.apply(c) for k, c in zone_colors.items()}
        self._write(calibrated, mode, speed)

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass

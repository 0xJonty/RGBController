"""Device + Zone + Backend abstractions — the single interface every backend implements.

The whole point (less code): `registry.detect()`, the UI, the preset system, and the
effect engine all speak only this interface. Adding hardware = adding one Backend
subclass; nothing else changes.
"""

from __future__ import annotations

from typing import Protocol

from .color import RGB, Calibration


class Zone:
    """A controllable RGB region of a device.

    `led_count` > 1 marks an addressable zone (e.g. AIO ARGB header / RAM strip),
    enabling per-LED effects like flowing rainbow. `led_count == 1` is a single color.
    """

    def __init__(self, key: str, name: str, led_count: int = 1):
        self.key = key
        self.name = name
        self.led_count = max(1, led_count)
        self.enabled = True
        self.color = RGB(255, 255, 255)


class Device(Protocol):
    """Hardware device exposing one or more zones.

    `apply()` is the only write path. Implementations MUST be idempotent and must not
    raise on transient transport hiccups during effects — log and skip a frame instead.
    """

    id: str
    name: str
    bus: str  # human label: "USB", "SMBus", "GPU I2C"
    zones: list[Zone]
    calibration: Calibration

    def apply(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        ...

    def close(self) -> None:
        ...


class Backend(Protocol):
    """Detects zero or more devices on one transport. `detect()` never raises."""

    name: str

    def detect(self) -> list[Device]:
        ...


class BaseDevice:
    """Common Device behaviour. Backends subclass and implement `_write`."""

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

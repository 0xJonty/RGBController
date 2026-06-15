"""Mock backend — lets the full UI / preset / effect stack run with no hardware.

Used for development on WSL/Linux and as a smoke test on any machine. Mirrors the
real device topology (mobo + AIO, RAM, GPU) so the UI looks identical to production.
Enabled only when RGBCTL_MOCK=1 (so it never appears on the real Windows host).
"""

from __future__ import annotations

import os

from ..core.color import RGB
from ..core.device import BaseDevice, Zone


class MockDevice(BaseDevice):
    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        # No hardware — record last state for inspection/tests.
        self.last = (dict(zone_colors), mode, speed)


class MockBackend:
    name = "mock"

    def detect(self) -> list[MockDevice]:
        if os.environ.get("RGBCTL_MOCK") != "1":
            return []
        return [
            MockDevice("mock-mobo", "ASRock X870 Pro RS (mock)", "USB",
                       [Zone("logo", "Logo"), Zone("argb1", "AIO ARGB Header", led_count=24)]),
            MockDevice("mock-ram", "ADATA XPG DDR5 (mock)", "SMBus",
                       [Zone(f"dimm{i}", f"DIMM {i}", led_count=8) for i in range(2)]),
            MockDevice("mock-gpu", "ASRock RX 9070 XT (mock)", "GPU I2C",
                       [Zone("argb", "ARGB Header"), Zone("top", "Top Side"), Zone("fan", "Fan")]),
        ]

"""Color primitives, brightness calibration, and effect frame generation.

One effect engine for every device — backends never implement effects themselves.
`effect_frame()` is a pure function: given an effect name, elapsed time, and the
base color, it returns the RGB to push to a zone this tick. The engine's single
animation thread (core/engine.py) calls each device's `apply()` with the computed frame.
"""

from __future__ import annotations

import colorsys
import math
from dataclasses import dataclass

# Supported modes. "static" needs no timer; the rest are animated.
MODES = ("static", "breathing", "cycle", "rainbow", "strobe")
ANIMATED_MODES = ("breathing", "cycle", "rainbow", "strobe")


def _clamp8(v: int) -> int:
    return 0 if v < 0 else 255 if v > 255 else int(v)


@dataclass(frozen=True)
class RGB:
    r: int
    g: int
    b: int

    def __post_init__(self) -> None:
        # Clamp on construction so malformed presets/UI input can never reach hardware.
        object.__setattr__(self, "r", _clamp8(self.r))
        object.__setattr__(self, "g", _clamp8(self.g))
        object.__setattr__(self, "b", _clamp8(self.b))

    def as_tuple(self) -> tuple[int, int, int]:
        return (self.r, self.g, self.b)

    def scaled(self, factor: float) -> "RGB":
        return RGB(round(self.r * factor), round(self.g * factor), round(self.b * factor))

    @staticmethod
    def from_hex(s: str) -> "RGB":
        s = s.lstrip("#")
        return RGB(int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))

    def to_hex(self) -> str:
        return f"#{self.r:02x}{self.g:02x}{self.b:02x}"


BLACK = RGB(0, 0, 0)


@dataclass(frozen=True)
class Calibration:
    """Per-device brightness correction to compensate for LED imbalance."""

    r: float = 1.0
    g: float = 1.0
    b: float = 1.0

    def apply(self, c: RGB) -> RGB:
        return RGB(round(c.r * self.r), round(c.g * self.g), round(c.b * self.b))


def effect_frame(mode: str, base: RGB, t: float, speed: int) -> RGB:
    """Return the RGB for a zone at elapsed time `t` (seconds) for `mode`.

    `speed` is 1..10; higher is faster. `static` returns `base` unchanged.
    """
    if mode == "static":
        return base
    # Map speed 1..10 to a cycle rate. ~0.25..2.5 Hz.
    hz = 0.25 * max(1, min(10, speed))
    phase = (t * hz) % 1.0

    if mode == "breathing":
        # Triangle 0->1->0 brightness on the base color.
        level = 1.0 - abs(2.0 * phase - 1.0)
        return base.scaled(level)
    if mode == "strobe":
        return base if phase < 0.5 else BLACK
    if mode == "cycle":
        # Sweep hue at full saturation/value, ignore base hue.
        return _from_hsv(phase, 1.0, 1.0)
    if mode == "rainbow":
        # Same as cycle (one colour per zone); no backend offsets the hue per LED yet.
        return _from_hsv(phase, 1.0, 1.0)
    return base


def _from_hsv(h: float, s: float, v: float) -> RGB:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    return RGB(round(r * 255), round(g * 255), round(b * 255))


def rainbow_for_led(t: float, speed: int, led_index: int, led_count: int) -> RGB:
    """Per-LED rainbow: spread the hue across the strip so it appears to flow."""
    hz = 0.25 * max(1, min(10, speed))
    offset = (led_index / max(1, led_count))
    return _from_hsv((t * hz + offset) % 1.0, 1.0, 1.0)

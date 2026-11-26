"""Effect engine — the single timer that animates every device.

Owns the detected devices and current preset state. For `static` mode it writes once
and idles (0% CPU — important for the always-on tray case). For animated modes it runs
one background thread that computes each zone's frame via `color.effect_frame` and calls
`device.apply()`. One loop drives all hardware; backends contain no effect logic.
"""

from __future__ import annotations

import threading
import time

from . import presets as presets_mod
from .color import ANIMATED_MODES, RGB, effect_frame, rainbow_for_led
from .device import Device

FRAME_HZ = 30  # animation refresh; transaction cost dominates, 30 is smooth + cheap


class Engine:
    def __init__(self, devices: list[Device]):
        self.devices = devices
        self.mode = "static"
        self.speed = 5
        # device id -> {zone key -> base RGB}
        self.base: dict[str, dict[str, RGB]] = {
            d.id: {z.key: z.color for z in d.zones} for d in devices
        }
        self.enabled: dict[str, dict[str, bool]] = {
            d.id: {z.key: True for z in d.zones} for d in devices
        }
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    # --- public API ---

    def set_zone_color(self, dev_id: str, zone_key: str, color: RGB) -> None:
        with self._lock:
            self.base[dev_id][zone_key] = color
        if self.mode == "static":
            self.apply_once()

    def set_zone_enabled(self, dev_id: str, zone_key: str, on: bool) -> None:
        with self._lock:
            self.enabled[dev_id][zone_key] = on
        if self.mode == "static":
            self.apply_once()

    def set_mode(self, mode: str, speed: int | None = None) -> None:
        with self._lock:
            self.mode = mode
            if speed is not None:
                self.speed = max(1, min(10, speed))
        self._restart_loop()

    def apply_preset(self, preset: presets_mod.Preset) -> None:
        with self._lock:
            self.mode = preset.mode
            self.speed = preset.speed
            for dev_id, zmap in preset.zones.items():
                if dev_id not in self.base:
                    continue
                for zkey, st in zmap.items():
                    if zkey in self.base[dev_id]:
                        self.base[dev_id][zkey] = st.color
                        self.enabled[dev_id][zkey] = st.enabled
        self._restart_loop()

    def snapshot_preset(self, name: str) -> presets_mod.Preset:
        with self._lock:
            zones = {
                dev: {z: presets_mod.ZoneState(self.base[dev][z], self.enabled[dev][z])
                      for z in self.base[dev]}
                for dev in self.base
            }
            return presets_mod.Preset(name=name, mode=self.mode, speed=self.speed, zones=zones)

    def apply_once(self) -> None:
        """Push current static colors to every device exactly once."""
        with self._lock:
            mode, speed = self.mode, self.speed
            base = {d: dict(z) for d, z in self.base.items()}
            enabled = {d: dict(z) for d, z in self.enabled.items()}
        import logging as _log
        _log.getLogger("rgbctl.engine").info("apply_once: mode=%s speed=%d devices=%d",
                                              mode, speed, len(self.devices))
        for dev in self.devices:
            colors = {
                zk: (base[dev.id][zk] if enabled[dev.id][zk] else RGB(0, 0, 0))
                for zk in base[dev.id]
            }
            try:
                dev.apply(colors, mode if mode != "static" else "static", speed)
            except Exception as e:
                _log.getLogger("rgbctl.engine").warning("apply failed for %s: %s", dev.name, e)

    def start(self) -> None:
        """Apply current state; spin the loop only if the mode is animated."""
        self._restart_loop()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            # Finish the current device write before starting another profile.
            self._thread.join()
            self._thread = None

    def close(self) -> None:
        self.stop()
        for d in self.devices:
            try:
                d.close()
            except Exception:
                pass

    # --- internals ---

    def _restart_loop(self) -> None:
        self.stop()
        self._stop.clear()
        if self.mode in ANIMATED_MODES:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        else:
            self.apply_once()

    def _run(self) -> None:
        t0 = time.monotonic()
        period = 1.0 / FRAME_HZ
        while not self._stop.is_set():
            t = time.monotonic() - t0
            with self._lock:
                mode, speed = self.mode, self.speed
                base = {d: dict(z) for d, z in self.base.items()}
                enabled = {d: dict(z) for d, z in self.enabled.items()}
            for dev in self.devices:
                colors = {}
                for z in dev.zones:
                    if not enabled[dev.id][z.key]:
                        colors[z.key] = RGB(0, 0, 0)
                    elif mode == "rainbow" and z.led_count > 1:
                        # addressable flowing rainbow handled per-LED downstream;
                        # pass the head color, backend expands using led_count.
                        colors[z.key] = rainbow_for_led(t, speed, 0, z.led_count)
                    else:
                        colors[z.key] = effect_frame(mode, base[dev.id][z.key], t, speed)
                try:
                    dev.apply(colors, mode, speed)
                except Exception:
                    pass
            self._stop.wait(period)

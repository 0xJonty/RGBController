"""Effect engine — the single timer that animates every device.

Owns the detected devices and current preset state. For `static` mode it writes only
what changed and idles (0% CPU — important for the always-on tray case). For animated
modes it runs one background thread on a fixed-rate schedule: a device that renders the
mode in hardware (`native_modes`) gets its base colors once per state change; every
other device gets a software frame from `color.effect_frame` each tick. One loop drives
all hardware; backends contain no effect logic.

Writes are incremental: a per-device record of what last reached the hardware (zone ->
output color after enabled-masking, plus mode and speed) means one picker movement on
one zone costs one transaction on one device, not a pass over the whole rig. Forced
full writes (`start`, `set_mode`, `apply_preset`, `apply_once()`) ignore the record and
start it afresh. A forced write restricted to some zones (`apply_once(zones=...)`,
`apply_preset(listed_zones_only=True)`) sends and records only those zones: every
other zone of that device is left unknown, so the next incremental write resends it.
Static output does not depend on speed, so in static mode a speed-only `set_mode` just
records the speed (no write) and the record's speed is ignored when diffing. A
`DeviceWriteError` naming its `failed_zones` leaves the other attempted zones recorded,
so one dead zone is the only one resent.

Failures: `failures()` always holds each failing device's latest message. The log gets
at most one WARNING per device per generation (a counter bumped by every change to the
requested state) and at most one recovery INFO, so a flaky device in an animation
cannot flood it; a new requested state re-arms both.

Threading: `_lock` guards requested state (mode/speed/base/enabled/failures) and is held
only briefly. `_write_lock` serialises every device write (Tk thread vs animation
thread) and guards the written-state record. Lock order is `_write_lock` then `_lock`.
`stop()` joins the thread, so it is never called while holding either lock.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from . import presets as presets_mod
from .color import ANIMATED_MODES, BLACK, RGB, effect_frame, rainbow_for_led
from .device import Device, DeviceWriteError

log = logging.getLogger("rgbctl.engine")

FRAME_HZ = 30  # animation refresh; transaction cost dominates, 30 is smooth + cheap

Results = dict[str, BaseException | None]
ZoneFilter = Mapping[str, Collection[str]]  # dev id -> zone keys to write


class Closeable(Protocol):
    def close(self) -> None:
        ...


@dataclass
class _Written:
    """What last reached one device successfully. A missing zone is unknown: resend."""

    mode: str
    speed: int
    colors: dict[str, RGB] = field(default_factory=dict)


def _same_output(rec: _Written | None, mode: str, speed: int) -> bool:
    """Whether `rec` was written under the same mode and, if it matters, speed."""
    return (rec is not None and rec.mode == mode
            and (rec.speed == speed or mode not in ANIMATED_MODES))


def _failed_keys(err: BaseException, attempted: dict[str, RGB]) -> set[str]:
    """Attempted zones that may not have reached the hardware.

    Only a `DeviceWriteError` naming at least one attempted zone narrows it; anything
    else (unknown failure, or a report naming none of the attempted zones) is all.
    """
    if isinstance(err, DeviceWriteError):
        named = err.failed_zones & attempted.keys()
        if named:
            return set(named)
    return set(attempted)


def _listed_keys(dev: Device, zones: ZoneFilter) -> frozenset[str]:
    """The zone keys of `dev` that `zones` lists (none when the device is unlisted)."""
    listed = zones.get(dev.id, ())
    return frozenset(z.key for z in dev.zones if z.key in listed)


def _describe(err: BaseException) -> str:
    return str(err) or type(err).__name__


class Engine:
    def __init__(
        self,
        devices: list[Device],
        owner: Closeable | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] | None = None,
        frame_hz: float = FRAME_HZ,
    ):
        """`owner` (the detection inventory) is closed once, after every device.

        `clock` and `wait(timeout) -> True to end the loop` drive the animation
        schedule; they are injectable so tests can run it on simulated time.
        """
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
        self._by_id = {d.id: d for d in devices}
        self._owner = owner
        self._clock = clock
        self._stop = threading.Event()
        self._wait = wait if wait is not None else self._stop.wait
        self._period = 1.0 / frame_hz
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._written: dict[str, _Written] = {}
        self._failures: dict[str, str] = {}
        # dev id -> state generation last warned / last logged as recovered. A new
        # generation re-arms both.
        self._warned: dict[str, int] = {}
        self._recovered: dict[str, int] = {}
        self._generation = 0
        self._closed = False

    # --- public API ---

    def set_zone_colors(self, dev_id: str, colors: dict[str, RGB]) -> None:
        """Update several zones' base colors; in static mode write that device once."""
        with self._lock:
            base = self.base[dev_id]
            unknown = colors.keys() - base.keys()
            if unknown:
                raise KeyError(f"{dev_id}: unknown zones {sorted(unknown)}")
            changed = {k: c for k, c in colors.items() if base[k] != c}
            if changed:
                base.update(changed)
                self._generation += 1
            static = self.mode == "static"
        if static:
            # Even with no change: zones a failed write left unknown are retried here.
            self._write_base(self._by_id[dev_id], force=False)

    def set_zone_color(self, dev_id: str, zone_key: str, color: RGB) -> None:
        self.set_zone_colors(dev_id, {zone_key: color})

    def set_zone_enabled(self, dev_id: str, zone_key: str, on: bool) -> None:
        with self._lock:
            enabled = self.enabled[dev_id]
            if zone_key not in enabled:
                raise KeyError(f"{dev_id}: unknown zone {zone_key!r}")
            if enabled[zone_key] != bool(on):
                enabled[zone_key] = bool(on)
                self._generation += 1
            static = self.mode == "static"
        if static:
            self._write_base(self._by_id[dev_id], force=False)

    def set_mode(self, mode: str, speed: int | None = None) -> None:
        with self._lock:
            if mode == self.mode and mode not in ANIMATED_MODES and speed is not None:
                # Static output ignores speed (a slider drag): record it, no write,
                # no restart. The written-state diff ignores speed here too.
                speed = max(1, min(10, speed))
                if speed != self.speed:
                    self.speed = speed
                    self._generation += 1
                    return
        # Stop first so the old loop never renders with the new state.
        self.stop()
        with self._lock:
            self.mode = mode
            if speed is not None:
                self.speed = max(1, min(10, speed))
            self._generation += 1
        self._start()

    def apply_preset(self, preset: presets_mod.Preset, *,
                     listed_zones_only: bool = False) -> Results:
        """Load a preset and force a full write.

        Returns per-device results when the resulting mode is static; `{}` when
        animated (the loop reports through `failures()`).

        `listed_zones_only` (static presets only) writes just the zones the preset
        lists; a device with none of its zones listed is not written and is absent
        from the results. Unlisted zones keep their base color and are not recorded
        as written.
        """
        if listed_zones_only and preset.mode in ANIMATED_MODES:
            # The animation loop has no zone filter; refuse before touching state.
            raise ValueError("listed_zones_only needs a static preset")
        self.stop()
        with self._lock:
            self.mode = preset.mode
            self.speed = max(1, min(10, preset.speed))
            for dev_id, zmap in preset.zones.items():
                if dev_id not in self.base:
                    continue
                for zkey, st in zmap.items():
                    if zkey in self.base[dev_id]:
                        self.base[dev_id][zkey] = st.color
                        self.enabled[dev_id][zkey] = st.enabled
            self._generation += 1
        return self._start(preset.zones if listed_zones_only else None)

    def snapshot_preset(self, name: str) -> presets_mod.Preset:
        with self._lock:
            zones = {
                dev: {z: presets_mod.ZoneState(self.base[dev][z], self.enabled[dev][z])
                      for z in self.base[dev]}
                for dev in self.base
            }
            return presets_mod.Preset(name=name, mode=self.mode, speed=self.speed, zones=zones)

    def apply_once(self, force: bool = True, zones: ZoneFilter | None = None) -> Results:
        """Push current base colors to every device once: dev id -> None or the error.

        `force=False` sends only zones whose output differs from the last successful
        write, so an in-sync device gets no transaction at all. `zones` restricts the
        write to the listed zone keys of each device: a device with none of its zones
        listed is not written and is absent from the result.
        """
        with self._lock:
            if self._closed:
                return {}
            mode, speed = self.mode, self.speed
        targets = [(dev, None if zones is None else _listed_keys(dev, zones))
                   for dev in self.devices]
        targets = [(dev, keys) for dev, keys in targets if keys is None or keys]
        log.info("apply_once: mode=%s speed=%d devices=%d force=%s filtered=%s",
                 mode, speed, len(targets), force, zones is not None)
        return {dev.id: self._write_base(dev, force, keys) for dev, keys in targets}

    def failures(self) -> dict[str, str]:
        """Snapshot: dev id -> short message for devices whose latest write failed."""
        with self._lock:
            return dict(self._failures)

    def start(self) -> Results:
        """Apply current state (forced); spin the loop only if the mode is animated."""
        self.stop()
        with self._lock:
            self._generation += 1
        return self._start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            # Finish the current device write before starting another profile.
            thread.join()

    def close(self) -> None:
        """Stop the loop, close every device, then release the owner's transports once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.stop()
        # Held so a write still in flight on another thread finishes before any
        # transport goes away; later writes see `_closed` and skip.
        with self._write_lock:
            for d in self.devices:
                try:
                    d.close()
                except Exception as e:
                    log.warning("closing %s failed: %s", d.name, e)
            if self._owner is not None:
                try:
                    self._owner.close()
                except Exception as e:
                    log.warning("releasing device transports failed: %s", e)

    # --- internals ---

    def _start(self, zones: ZoneFilter | None = None) -> Results:
        """Forced write of the current state (only `zones`, when given; static only).

        The caller has stopped the loop.
        """
        with self._lock:
            if self._closed:
                return {}
            animated = self.mode in ANIMATED_MODES
        if not animated:
            return self.apply_once(force=True, zones=zones)
        if zones is not None:
            raise ValueError("a zone filter needs a static mode")
        with self._write_lock:
            # Forget what was written so the first tick sends native devices every zone.
            self._written.clear()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="rgbctl-effects", daemon=True)
        self._thread.start()
        return {}

    def _masked(self, dev: Device) -> dict[str, RGB]:
        """Base colors with disabled zones black. Caller holds `_lock`."""
        base, on = self.base[dev.id], self.enabled[dev.id]
        # Device zone order is wire order (the GPU writes channels in dict order).
        return {z.key: base[z.key] if on[z.key] else BLACK for z in dev.zones}

    def _write_base(self, dev: Device, force: bool,
                    keys: Collection[str] | None = None) -> BaseException | None:
        """Write masked base colors: a static write, or a native effect's inputs.

        Unless forced, only zones whose output differs from the last successful write
        are sent; a mode change, or a speed change in an animated mode, makes every
        zone differ. `keys` limits the write to those zones.
        """
        with self._write_lock:
            with self._lock:
                if self._closed:
                    return None
                mode, speed = self.mode, self.speed
                want = self._masked(dev)
            if keys is not None:
                want = {k: c for k, c in want.items() if k in keys}
            if force:
                # Trust nothing recorded: zones a filtered write skips become unknown
                # instead of keeping a possibly stale entry.
                self._written.pop(dev.id, None)
                prev = None
            else:
                prev = self._written.get(dev.id)
            if _same_output(prev, mode, speed):
                want = {k: c for k, c in want.items() if prev.colors.get(k) != c}
            if not want:
                return None
            return self._apply(dev, want, mode, speed)

    def _apply(self, dev: Device, colors: dict[str, RGB], mode: str,
               speed: int) -> BaseException | None:
        """One device write + its bookkeeping. Caller holds `_write_lock`."""
        try:
            dev.apply(colors, mode, speed)
        except Exception as e:
            err: BaseException | None = e
            # Failed zones are forgotten so the next write retries them; the rest of
            # the attempt is recorded only when the backend named what failed.
            failed = _failed_keys(e, colors)
        else:
            err = None
            failed = set()
        rec = self._written.get(dev.id)
        if not _same_output(rec, mode, speed):
            rec = self._written[dev.id] = _Written(mode, speed)
        rec.speed = speed
        for k, c in colors.items():
            if k in failed:
                rec.colors.pop(k, None)
            else:
                rec.colors[k] = c
        self._record_outcome(dev, err)
        return err

    def _record_outcome(self, dev: Device, err: BaseException | None) -> None:
        """Track failures; log at most one warning and one recovery per generation.

        `failures()` always gets the latest message. A device that alternates between
        messages, or between failing and succeeding, stays quiet until the requested
        state changes.
        """
        with self._lock:
            gen = self._generation
            if err is None:
                if self._failures.pop(dev.id, None) is None:
                    return
                if self._recovered.get(dev.id) == gen:
                    return
                self._recovered[dev.id] = gen
                msg = None
            else:
                msg = _describe(err)
                self._failures[dev.id] = msg
                if self._warned.get(dev.id) == gen:
                    return
                self._warned[dev.id] = gen
        if msg is None:
            log.info("%s: writes recovered", dev.name)
        else:
            log.warning("%s: write failed: %s", dev.name, msg)

    def _run(self) -> None:
        # Frame k is due at anchor + k * period, measured from when frame k started,
        # so device write time is absorbed instead of added to the period.
        period = self._period
        t0 = anchor = self._clock()
        k = 0
        while not self._stop.is_set():
            self._tick(self._clock() - t0)
            k += 1
            now = self._clock()
            if now - (anchor + k * period) > period:
                # More than a frame behind (slow bus, suspended process): drop the
                # missed frames and restart the schedule from now, never burst.
                anchor, k = now, 0
            if self._wait(max(0.0, anchor + k * period - now)):
                break

    def _tick(self, t: float) -> None:
        with self._lock:
            mode, speed = self.mode, self.speed
            base = {d: dict(z) for d, z in self.base.items()}
            enabled = {d: dict(z) for d, z in self.enabled.items()}
        for dev in self.devices:
            if self._stop.is_set():
                return  # a profile change is waiting; don't start another device write
            if mode in getattr(dev, "native_modes", ()):
                # Hardware renders the effect: resend only when its inputs change.
                self._write_base(dev, force=False)
                continue
            frame: dict[str, RGB] = {}
            for z in dev.zones:
                if not enabled[dev.id][z.key]:
                    frame[z.key] = BLACK
                elif mode == "rainbow" and z.led_count > 1:
                    # addressable zone: send the head colour of the per-LED rainbow. No
                    # backend expands it per LED yet (ENE writes one colour to every LED).
                    frame[z.key] = rainbow_for_led(t, speed, 0, z.led_count)
                else:
                    frame[z.key] = effect_frame(mode, base[dev.id][z.key], t, speed)
            with self._write_lock:
                if self._closed:
                    return
                self._apply(dev, frame, mode, speed)

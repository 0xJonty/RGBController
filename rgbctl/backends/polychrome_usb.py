"""ASRock Polychrome USB backend — motherboard onboard RGB + ARGB headers (incl. AIO).

Transport: USB HID, VID 0x26CE with any PID enumerated (board revisions may differ);
the known PID 0x01A2 is retried for hidapi builds that ignore PID 0. No admin required.
Confirmed present on the user's X870 Pro RS (Device Manager shows VID_26CE).

Protocol (ported from OpenRGB ASRockPolychromeUSBController.cpp):
  65-byte HID write (byte[0] = report id 0x00), then 64-byte read.
  SET_ZONE (0x10) packet:
      buf[1] = 0x10 (SET_ZONE)
      buf[3] = zone id (see ZONES)
      buf[4] = mode   (0x01 static, 0x02 breathing, 0x03 strobe,
                       0x04 spectrum-cycle, 0x0E rainbow)
      buf[5..7] = g, r, b for ARGB header zones (GRB strips); r, g, b for all others
      buf[8] = speed  (0x00 fastest .. 0xFF slowest)
  LED-count config read (READ_HEADER 0x14 / LEDCOUNT_CFG 0x02) tells which zones exist;
  a zone byte of 0x1E means not present.

On this rig the AIO is on ARGB Header 2 (zone 0x03); ARGB Header 1 (0x02) is unplugged
and excluded at probe time (`_DISCONNECTED_ZONES`).
v1 drives whole-zone color + the board's hardware effect modes (lowest input lag, no
per-frame USB traffic for hardware effects: `native_modes` makes the engine send each
hardware effect once per state change). Per-LED direct streaming (0xE3/0xE4 chunk path)
is a future enhancement; noted in README.

Detection sends only READ_HEADER requests. The RGSWAP write-back (matches OpenRGB) is
deferred to the first apply, so launching just to inspect devices changes nothing.
"""

from __future__ import annotations

import logging

from ..core.color import RGB
from ..core.device import BaseDevice, DeviceWriteError, Zone

log = logging.getLogger("rgbctl.polychrome")

VID = 0x26CE
PID = 0x01A2

WRITE_LEN = 65
READ_LEN = 64

SET_ZONE = 0x10
READ_HEADER = 0x14
WRITE_HEADER = 0x15
LEDCOUNT_CFG = 0x02
RGSWAP_CFG = 0x04
HEADER1_CFG = 0x01
ZONE_UNAVAILABLE = 0x1E
DATA_OFFSET = 0x04      # config payload starts at resp[4]
LEDCOUNT_LEN = DATA_OFFSET + 8  # one max-LED byte per zone 0x00-0x07

# ARGB headers physically unplugged on this rig — hardware can't detect open connectors.
# AIO is on ARGB Header 2 (0x03); Header 1 (0x02) and Audio/Header 3 (0x07) are empty.
_DISCONNECTED_ZONES = {0x02, 0x07}

# ARGB header zones drive WS2812/SK6812 strips which use GRB wire order.
# Onboard zones (PCB, PCH, IO Cover) and RGB headers use standard RGB order.
_GRB_ZONES = {0x02, 0x03, 0x07}  # ARGB Header 1, ARGB Header 2, Audio/ARGB Header 3

ZONES = {
    0x00: "RGB Header 1",
    0x01: "RGB Header 2",
    0x02: "ARGB Header 1",
    0x03: "ARGB Header 2",
    0x04: "PCH",
    0x05: "IO Cover",
    0x06: "PCB",
    0x07: "Audio / ARGB Header 3",
}

MODE_MAP = {
    "static": 0x01,
    "breathing": 0x02,
    "strobe": 0x03,
    "cycle": 0x04,
    "rainbow": 0x0E,
}


def _speed_byte(speed: int) -> int:
    speed = max(1, min(10, speed))
    return round((10 - speed) / 9 * 0xFF)


# Probe-failure fallback: common ARGB + RGB zones, minus headers unplugged on this rig.
_FALLBACK_ZONES = tuple(z for z in (0x00, 0x02, 0x03) if z not in _DISCONNECTED_ZONES)


class PolychromeUSBDevice(BaseDevice):
    # Hardware effects from MODE_MAP: the board animates these itself.
    native_modes = frozenset({"breathing", "strobe", "cycle", "rainbow"})

    def __init__(self, hid_dev, zone_ids: dict[str, int], led_counts: dict[str, int],
                 rgswap: int | None = None):
        zones = [Zone(f"z{zid}", ZONES.get(zid, f"Zone {zid}"),
                      led_count=led_counts.get(f"z{zid}", 1))
                 for zid in zone_ids.values()]
        super().__init__("polychrome-usb", "ASRock Polychrome", "USB", zones)
        self._dev = hid_dev  # exclusive to this device; close() releases it once
        self._zone_id = zone_ids
        # RGSWAP byte read at probe time (None = no valid reply). Written back on the
        # first apply only, never during detection.
        self._rgswap = rgswap
        self._rgswap_pending = True

    def _write_rgswap_once(self) -> None:
        self._rgswap_pending = False  # once per device: the value is read-only noise
        if self._rgswap is None:
            log.info("Polychrome: no valid RGSWAP reply at probe; skipping write-back")
            return
        req = bytearray(WRITE_LEN)
        req[0x01] = WRITE_HEADER
        req[0x03] = RGSWAP_CFG
        req[DATA_OFFSET] = self._rgswap
        try:
            n = self._dev.write(bytes(req))
            self._dev.read(READ_LEN, timeout_ms=50)
            if n is not None and n < 0:
                raise OSError(f"hid write returned {n}")
        except Exception as e:
            # Not fatal: CLAUDE.md records the write-back has no effect on this board.
            log.warning("Polychrome RGSWAP write-back failed: %s", e)

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        if self._rgswap_pending:
            self._write_rgswap_once()
        hw_mode = MODE_MAP.get(mode, 0x01)
        spd = _speed_byte(speed)
        failed: dict[str, str] = {}  # zone key -> reason
        for zkey, color in zone_colors.items():
            zid = self._zone_id.get(zkey)
            if zid is None:
                log.debug("ignoring unknown zone %s", zkey)
                continue
            buf = bytearray(WRITE_LEN)
            buf[0x01] = SET_ZONE
            buf[0x03] = zid
            buf[0x04] = hw_mode
            # ARGB header zones use WS2812/SK6812 strips (GRB wire order).
            # Onboard and RGB-header zones use standard RGB order.
            grb = zid in _GRB_ZONES
            buf[0x05] = color.g if grb else color.r
            buf[0x06] = color.r if grb else color.g
            buf[0x07] = color.b
            buf[0x08] = spd
            buf[0x09] = 0xFF  # brightness — 0x00 renders black regardless of color
            # Best effort: one bad zone must not stop the rest of the board updating.
            try:
                n = self._dev.write(bytes(buf))
                resp = self._dev.read(READ_LEN, timeout_ms=50)
            except Exception as e:
                log.debug("zone %s write failed: %s", zkey, e)
                failed[zkey] = str(e)
                continue
            if n is not None and n < 0:
                log.debug("zone %s write returned %s", zkey, n)
                failed[zkey] = f"hid write returned {n}"
                continue
            log.info("zone %s -> mode=0x%02X rgb=(%d,%d,%d) written=%s resp[0:4]=%s",
                     zkey, hw_mode, color.r, color.g, color.b, n,
                     list(resp[:4]) if resp else None)
        if failed:
            detail = ", ".join(f"{k} ({why})" for k, why in failed.items())
            raise DeviceWriteError(f"{self.name}: failed zones: {detail}",
                                   failed_zones=set(failed))

    def close(self) -> None:
        # Idempotent so device shutdown and PolychromeUSBBackend.close() can both run.
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception as e:
                log.debug("Polychrome HID close failed: %s", e)


class PolychromeUSBBackend:
    name = "polychrome_usb"

    def __init__(self):
        self._dev = None  # raw HID handle until a device takes it over
        self._devices: list[PolychromeUSBDevice] = []

    def close(self) -> None:
        devices, self._devices = self._devices, []
        for d in devices:
            d.close()
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception as e:
                log.debug("Polychrome HID close failed: %s", e)

    def detect(self) -> list[PolychromeUSBDevice]:
        self.close()  # a re-detect must not leak the previous handle
        try:
            import hid
        except Exception as e:
            log.info("hidapi not available: %s", e)
            return []

        # Enumerate all VID_26CE interfaces (any PID — different X870 revisions may differ).
        # Prefer usage_page 0xFF00 (vendor-specific RGB control); fall back to first found.
        all_ifaces = hid.enumerate(VID, 0)
        if not all_ifaces:
            # Some hidapi builds ignore pid=0; retry with the known PID.
            all_ifaces = hid.enumerate(VID, PID)
        if not all_ifaces:
            return []

        for i in all_ifaces:
            log.info("  HID iface: PID=0x%04X usage_page=0x%04X usage=0x%04X iface#=%s path=%s",
                     i.get("product_id", 0), i.get("usage_page", 0), i.get("usage", 0),
                     i.get("interface_number", "?"), i.get("path", b"")[:60])

        # Prefer vendor-specific usage_page (0xFF00); some boards use 0xFFA0 or 0xFF01.
        preferred = next((i for i in all_ifaces
                          if i.get("usage_page", 0) & 0xFF00 == 0xFF00), None)
        chosen = preferred or all_ifaces[0]
        log.info("Polychrome USB: chose PID=0x%04X usage_page=0x%04X iface=%s",
                 chosen.get("product_id", 0), chosen.get("usage_page", 0),
                 chosen.get("interface_number", "?"))
        path = chosen["path"]

        try:
            self._dev = hid.device()
            self._dev.open_path(path)
            self._dev.set_nonblocking(False)
        except Exception as e:
            log.warning("failed opening Polychrome USB: %s", e)
            self.close()
            return []

        try:
            zone_ids, led_counts, rgswap = self._probe_zones(self._dev)
            if not zone_ids:
                # config read failed — fall back to common zones that are plugged in
                zone_ids = {f"z{zid}": zid for zid in _FALLBACK_ZONES}
                led_counts = {}
            # rgswap stays None unless the probe read a valid byte: nothing is written
            # back from a substituted value.
            device = PolychromeUSBDevice(self._dev, zone_ids, led_counts, rgswap)
        except BaseException:
            self.close()
            raise
        self._dev = None  # ownership moved to the device; close() reaches it via _devices
        self._devices = [device]
        return [device]

    def _read_header(self, dev, cfg: int) -> list[int]:
        """Send READ_HEADER request and return response bytes."""
        req = bytearray(WRITE_LEN)
        req[0x01] = READ_HEADER
        req[0x03] = cfg
        dev.write(bytes(req))
        resp = dev.read(READ_LEN, timeout_ms=200)
        return list(resp) if resp else []

    def _probe_zones(self, dev) -> tuple[dict[str, int], dict[str, int], int | None]:
        """Read the three config tables (led counts, rgswap, availability). Read-only.

        Returns ({} , {}, None) when the LED-count table is missing or short: zones are
        then unknown and the caller uses the fallback set.
        """
        try:
            # Table 1: max LED counts per zone (8 bytes starting at resp[4])
            led_resp = self._read_header(dev, LEDCOUNT_CFG)
            if len(led_resp) < LEDCOUNT_LEN:
                log.info("Polychrome LEDCOUNT reply too short (%d bytes); probe failed",
                         len(led_resp))
                return {}, {}, None
            maxleds = led_resp[DATA_OFFSET:LEDCOUNT_LEN]

            # Table 2: RGSwap bitmask (byte at resp[4]); None = no valid reply, so the
            # write-back is skipped rather than writing a substituted 0.
            rg_resp = self._read_header(dev, RGSWAP_CFG)
            rgswap = rg_resp[DATA_OFFSET] if len(rg_resp) > DATA_OFFSET else None

            # Table 3: zone-availability bitmask (byte at resp[4])
            h1_resp = self._read_header(dev, HEADER1_CFG)
            avail_byte = h1_resp[DATA_OFFSET] if len(h1_resp) > DATA_OFFSET else 0xFF

            log.info("Polychrome init: maxleds=%s rgswap=%s avail=0x%02X", maxleds,
                     "none" if rgswap is None else f"0x{rgswap:02X}", avail_byte)
        except Exception as e:
            log.debug("zone probe failed: %s", e)
            return {}, {}, None

        zone_ids: dict[str, int] = {}
        led_counts: dict[str, int] = {}
        for zid in ZONES:
            count = maxleds[zid]
            if count == ZONE_UNAVAILABLE or count == 0:
                continue
            if zid in _DISCONNECTED_ZONES:
                continue
            # Also check the header1 availability bitmask
            if not ((avail_byte >> zid) & 1) and avail_byte != 0:
                continue
            key = f"z{zid}"
            zone_ids[key] = zid
            led_counts[key] = count
        return zone_ids, led_counts, rgswap

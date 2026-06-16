"""ASRock Polychrome USB backend — motherboard onboard RGB + ARGB headers (incl. AIO).

Transport: USB HID, VID 0x26CE PID 0x01A2. No admin required. Confirmed present on the
user's X870 Pro RS (Device Manager shows VID_26CE).

Protocol (ported from OpenRGB ASRockPolychromeUSBController.cpp):
  65-byte HID write (byte[0] = report id 0x00), then 64-byte read.
  SET_ZONE (0x10) packet:
      buf[1] = 0x10 (SET_ZONE)
      buf[3] = zone id (see ZONES)
      buf[4] = mode   (0x01 static, 0x02 breathing, 0x03 strobe,
                       0x04 spectrum-cycle, 0x0E rainbow)
      buf[5..7] = g, r, b  (RGSwap is disabled after init, so green/red are swapped)
      buf[8] = speed  (0x00 fastest .. 0xFF slowest)
  LED-count config read (READ_HEADER 0x14 / LEDCOUNT_CFG 0x02) tells which zones exist;
  a zone byte of 0x1E means not present.

The AIO ARGB lives on one of the ARGB headers, so controlling ARGB1/ARGB2 controls it.
v1 drives whole-zone color + the board's hardware effect modes (lowest input lag, no
per-frame USB traffic for hardware effects). Per-LED direct streaming (0xE3/0xE4 chunk
path) is a future enhancement; noted in README.
"""

from __future__ import annotations

import logging

from ..core.color import RGB
from ..core.device import BaseDevice, Zone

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

# ARGB headers physically unplugged on this rig — hardware can't detect open connectors.
# AIO is on ARGB Header 2 (0x03); Header 1 (0x02) and Audio/Header 3 (0x07) are empty.
_DISCONNECTED_ZONES = {0x02, 0x07}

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


class PolychromeUSBDevice(BaseDevice):
    def __init__(self, hid_dev, zone_ids: dict[str, int], led_counts: dict[str, int],
                 rgswap: int = 0):
        zones = [Zone(f"z{zid}", ZONES.get(zid, f"Zone {zid}"),
                      led_count=led_counts.get(f"z{zid}", 1))
                 for zid in zone_ids.values()]
        super().__init__("polychrome-usb", "ASRock Polychrome", "USB", zones)
        self._dev = hid_dev
        self._zone_id = zone_ids
        self._rgswap = rgswap  # per-zone bitmask: bit N set → hardware swaps R↔G for zone N

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        hw_mode = MODE_MAP.get(mode, 0x01)
        spd = _speed_byte(speed)
        for zkey, color in zone_colors.items():
            zid = self._zone_id.get(zkey)
            if zid is None:
                continue
            buf = bytearray(WRITE_LEN)
            buf[0x01] = SET_ZONE
            buf[0x03] = zid
            buf[0x04] = hw_mode
            # If hardware RGSwap enabled for this zone, it internally swaps R↔G,
            # so we pre-swap to compensate. If disabled, send R,G,B as-is.
            swap = bool((self._rgswap >> zid) & 1)
            buf[0x05] = color.g if swap else color.r
            buf[0x06] = color.r if swap else color.g
            buf[0x07] = color.b
            buf[0x08] = spd
            buf[0x09] = 0xFF  # brightness — 0x00 renders black regardless of color
            try:
                n = self._dev.write(bytes(buf))
                resp = self._dev.read(READ_LEN, timeout_ms=50)
                log.info("zone %s -> mode=0x%02X rgb=(%d,%d,%d) written=%s resp[0:4]=%s",
                         zkey, hw_mode, color.r, color.g, color.b, n,
                         list(resp[:4]) if resp else None)
            except Exception as e:
                log.warning("zone %s write failed: %s", zkey, e)

    def close(self) -> None:
        try:
            self._dev.close()
        except Exception:
            pass


class PolychromeUSBBackend:
    name = "polychrome_usb"

    def detect(self) -> list[PolychromeUSBDevice]:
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
            dev = hid.device()
            dev.open_path(path)
            dev.set_nonblocking(False)
        except Exception as e:
            log.warning("failed opening Polychrome USB: %s", e)
            return []

        zone_ids, led_counts, rgswap = self._probe_zones(dev)
        if not zone_ids:
            # config read failed — fall back to common ARGB + RGB zones
            zone_ids = {"z0": 0x00, "z2": 0x02, "z3": 0x03}
            led_counts = {}
            rgswap = 0
        return [PolychromeUSBDevice(dev, zone_ids, led_counts, rgswap)]

    def _read_header(self, dev, cfg: int) -> list[int]:
        """Send READ_HEADER request and return response bytes."""
        req = bytearray(WRITE_LEN)
        req[0x01] = READ_HEADER
        req[0x03] = cfg
        dev.write(bytes(req))
        resp = dev.read(READ_LEN, timeout_ms=200)
        return list(resp) if resp else []

    def _write_header(self, dev, cfg: int, data: list[int]) -> None:
        req = bytearray(WRITE_LEN)
        req[0x01] = WRITE_HEADER
        req[0x03] = cfg
        for i, b in enumerate(data):
            req[0x04 + i] = b
        dev.write(bytes(req))
        dev.read(READ_LEN, timeout_ms=50)

    def _probe_zones(self, dev) -> tuple[dict[str, int], dict[str, int], int]:
        """Read all three config tables (led counts, rgswap, availability) and init board."""
        try:
            # Table 1: max LED counts per zone (8 bytes starting at resp[4])
            led_resp = self._read_header(dev, LEDCOUNT_CFG)
            if not led_resp:
                return {}, {}, 0
            maxleds = led_resp[4:12]

            # Table 2: RGSwap bitmask (byte at resp[4])
            rg_resp = self._read_header(dev, RGSWAP_CFG)
            rgswap_byte = rg_resp[4] if len(rg_resp) > 4 else 0

            # Table 3: zone-availability bitmask (byte at resp[4])
            h1_resp = self._read_header(dev, HEADER1_CFG)
            avail_byte = h1_resp[4] if len(h1_resp) > 4 else 0xFF

            log.info("Polychrome init: maxleds=%s rgswap=0x%02X avail=0x%02X",
                     maxleds, rgswap_byte, avail_byte)

            # Write RGSwap config back (disables swap for headers/addressable, matches OpenRGB)
            self._write_header(dev, RGSWAP_CFG, [rgswap_byte])

        except Exception as e:
            log.debug("zone probe failed: %s", e)
            return {}, {}, 0

        zone_ids: dict[str, int] = {}
        led_counts: dict[str, int] = {}
        for zid in ZONES:
            if zid >= len(maxleds):
                break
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
        return zone_ids, led_counts, rgswap_byte

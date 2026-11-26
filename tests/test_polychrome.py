"""ASRock Polychrome USB backend: read-only detection, GRB layout, failure reporting.

A fake `hid` module stands in for hidapi, so no USB device is ever opened.
"""

import logging
import sys
import types

import pytest

from rgbctl.backends import polychrome_usb as pc
from rgbctl.core.color import RGB
from rgbctl.core.device import DeviceWriteError

# LED counts per zone id 0x00-0x07: ARGB headers report 80, onboard zones 1.
MAXLEDS = [1, 1, 80, 80, 1, 1, 1, 80]


def _reply(cfg_byte_list):
    resp = [0] * pc.READ_LEN
    for i, b in enumerate(cfg_byte_list):
        resp[pc.DATA_OFFSET + i] = b
    return resp


class FakeHIDDevice:
    def __init__(self, replies=None, write_results=None, nonblocking_error=None):
        # replies: READ_HEADER cfg -> response list (missing = empty read / timeout).
        self.replies = replies if replies is not None else {
            pc.LEDCOUNT_CFG: _reply(MAXLEDS),
            pc.RGSWAP_CFG: _reply([0x5A]),
            pc.HEADER1_CFG: _reply([0xFF]),
        }
        self.write_results = write_results or {}  # zone id -> int return or Exception
        self.nonblocking_error = nonblocking_error
        self.writes: list[bytes] = []
        self.closes = 0
        self._last = None

    def open_path(self, path):
        self.path = path

    def set_nonblocking(self, flag):
        if self.nonblocking_error:
            raise self.nonblocking_error

    def write(self, data):
        self.writes.append(bytes(data))
        self._last = data
        if data[1] == pc.SET_ZONE and data[3] in self.write_results:
            r = self.write_results[data[3]]
            if isinstance(r, Exception):
                raise r
            return r
        return len(data)

    def read(self, n, timeout_ms=0):
        if self._last is not None and self._last[1] == pc.READ_HEADER:
            return list(self.replies.get(self._last[3], []))
        return [0] * n

    def close(self):
        self.closes += 1


@pytest.fixture
def fake_hid(monkeypatch):
    holder = types.SimpleNamespace(dev=FakeHIDDevice())
    mod = types.ModuleType("hid")
    mod.enumerate = lambda vid, pid: [{"path": b"fake", "product_id": pc.PID,
                                       "usage_page": 0xFF00, "usage": 1,
                                       "interface_number": 0}]
    mod.device = lambda: holder.dev
    monkeypatch.setitem(sys.modules, "hid", mod)
    return holder


def _cmds(dev):
    return [w[1] for w in dev.writes]


def test_detection_sends_only_read_header(fake_hid):
    backend = pc.PolychromeUSBBackend()
    [device] = backend.detect()
    assert _cmds(fake_hid.dev) == [pc.READ_HEADER] * 3
    assert all(len(w) == pc.WRITE_LEN for w in fake_hid.dev.writes)
    # 0x02 and 0x07 are unplugged on this rig and excluded at probe time.
    assert [z.key for z in device.zones] == ["z0", "z1", "z3", "z4", "z5", "z6"]
    assert {z.key: z.led_count for z in device.zones}["z3"] == 80


def test_rgswap_written_back_once_on_first_apply(fake_hid):
    [device] = pc.PolychromeUSBBackend().detect()
    fake_hid.dev.writes.clear()
    device.apply({"z6": RGB(1, 2, 3)}, "static", 5)
    hdr, zone = fake_hid.dev.writes
    assert (hdr[1], hdr[3], hdr[4]) == (pc.WRITE_HEADER, pc.RGSWAP_CFG, 0x5A)
    assert zone[1] == pc.SET_ZONE

    fake_hid.dev.writes.clear()
    device.apply({"z6": RGB(1, 2, 3)}, "static", 5)
    assert _cmds(fake_hid.dev) == [pc.SET_ZONE]


@pytest.mark.parametrize("rgswap_reply", [[], [0, 0, 0, 0]])
def test_short_rgswap_reply_skips_write_back(fake_hid, rgswap_reply, caplog):
    fake_hid.dev.replies[pc.RGSWAP_CFG] = rgswap_reply
    [device] = pc.PolychromeUSBBackend().detect()
    with caplog.at_level(logging.INFO, logger="rgbctl.polychrome"):
        device.apply({"z6": RGB(1, 2, 3)}, "static", 5)
    assert pc.WRITE_HEADER not in _cmds(fake_hid.dev)
    assert "RGSWAP" in caplog.text


@pytest.mark.parametrize("ledcount_reply", [[], [0] * 8, [0] * 11])
def test_short_ledcount_reply_uses_fallback_without_unplugged_zones(fake_hid, ledcount_reply):
    fake_hid.dev.replies[pc.LEDCOUNT_CFG] = ledcount_reply
    [device] = pc.PolychromeUSBBackend().detect()
    keys = [z.key for z in device.zones]
    assert keys == ["z0", "z3"]
    assert "z2" not in keys and "z7" not in keys
    device.apply({k: RGB(1, 2, 3) for k in keys}, "static", 5)
    assert pc.WRITE_HEADER not in _cmds(fake_hid.dev)  # nothing valid to write back


def test_set_zone_layout_grb_and_rgb(fake_hid):
    [device] = pc.PolychromeUSBBackend().detect()
    fake_hid.dev.writes.clear()
    device.apply({"z3": RGB(10, 20, 30), "z6": RGB(10, 20, 30)}, "static", 10)
    zones = {w[3]: w for w in fake_hid.dev.writes if w[1] == pc.SET_ZONE}

    grb = zones[0x03]  # ARGB Header 2 (AIO): WS2812 GRB wire order
    assert len(grb) == 65 and grb[0] == 0x00
    assert (grb[4], grb[5], grb[6], grb[7], grb[8], grb[9]) == (0x01, 20, 10, 30, 0x00, 0xFF)

    rgb = zones[0x06]  # PCB: standard RGB order
    assert len(rgb) == 65
    assert (rgb[4], rgb[5], rgb[6], rgb[7], rgb[9]) == (0x01, 10, 20, 30, 0xFF)


def test_native_modes_are_the_hardware_effects():
    assert pc.PolychromeUSBDevice.native_modes == frozenset(
        {"breathing", "strobe", "cycle", "rainbow"})
    assert pc.PolychromeUSBDevice.native_modes == set(pc.MODE_MAP) - {"static"}


def test_native_mode_packet_carries_hardware_effect(fake_hid):
    [device] = pc.PolychromeUSBBackend().detect()
    fake_hid.dev.writes.clear()
    device.apply({"z3": RGB(255, 0, 0)}, "rainbow", 1)
    [pkt] = [w for w in fake_hid.dev.writes if w[1] == pc.SET_ZONE]
    assert (pkt[4], pkt[8]) == (pc.MODE_MAP["rainbow"], 0xFF)


def test_subset_writes_only_requested_zones(fake_hid):
    [device] = pc.PolychromeUSBBackend().detect()
    device.apply({}, "static", 5)  # consumes the one-time RGSWAP write-back
    fake_hid.dev.writes.clear()
    device.apply({"z6": RGB(1, 2, 3)}, "static", 5)
    assert [(w[1], w[3]) for w in fake_hid.dev.writes] == [(pc.SET_ZONE, 0x06)]


def test_failed_zones_reported_after_attempting_all(fake_hid, caplog):
    fake_hid.dev.write_results = {0x03: -1, 0x06: OSError("pipe")}
    [device] = pc.PolychromeUSBBackend().detect()
    colors = {z.key: RGB(1, 2, 3) for z in device.zones}
    with caplog.at_level(logging.DEBUG, logger="rgbctl.polychrome"):
        with pytest.raises(DeviceWriteError) as ei:
            device.apply(colors, "static", 5)
    msg = str(ei.value)
    assert "z3" in msg and "z6" in msg and "z0" not in msg
    # Zone keys, so the engine records the other zones as written.
    assert ei.value.failed_zones == {"z3", "z6"}
    written = {w[3] for w in fake_hid.dev.writes if w[1] == pc.SET_ZONE}
    assert written == {0x00, 0x01, 0x03, 0x04, 0x05, 0x06}
    # Per-zone failures stay at DEBUG; the engine reports once per state change.
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_open_failure_closes_handle(fake_hid):
    fake_hid.dev = FakeHIDDevice(nonblocking_error=OSError("busy"))
    backend = pc.PolychromeUSBBackend()
    assert backend.detect() == []
    assert fake_hid.dev.closes == 1
    backend.close()
    assert fake_hid.dev.closes == 1


def test_close_releases_hid_once(fake_hid):
    backend = pc.PolychromeUSBBackend()
    [device] = backend.detect()
    device.close()
    backend.close()
    backend.close()
    assert fake_hid.dev.closes == 1


def test_read_failure_marks_only_that_zone_failed(fake_hid):
    [device] = pc.PolychromeUSBBackend().detect()
    real_read = fake_hid.dev.read

    def read(n, timeout_ms=0):
        if fake_hid.dev._last[1] == pc.SET_ZONE and fake_hid.dev._last[3] == 0x04:
            raise OSError("read timeout")
        return real_read(n, timeout_ms)

    fake_hid.dev.read = read
    with pytest.raises(DeviceWriteError) as ei:
        device.apply({"z3": RGB(1, 2, 3), "z4": RGB(1, 2, 3)}, "static", 5)
    assert ei.value.failed_zones == {"z4"}


def test_unknown_zone_key_is_not_reported_failed(fake_hid):
    [device] = pc.PolychromeUSBBackend().detect()
    fake_hid.dev.write_results = {0x06: -1}
    with pytest.raises(DeviceWriteError) as ei:
        device.apply({"z6": RGB(1, 2, 3), "nope": RGB(1, 2, 3)}, "static", 5)
    assert ei.value.failed_zones == {"z6"}


def test_successful_zone_writes_log_at_info(fake_hid, caplog):
    # -v (logging.INFO) shows each color change, as before the failure-reporting rework.
    [device] = pc.PolychromeUSBBackend().detect()
    with caplog.at_level(logging.INFO, logger="rgbctl.polychrome"):
        device.apply({"z3": RGB(10, 20, 30), "z6": RGB(40, 50, 60)}, "static", 5)
    zone_logs = [r for r in caplog.records if r.getMessage().startswith("zone ")]
    assert [r.levelno for r in zone_logs] == [logging.INFO, logging.INFO]
    assert "rgb=(10,20,30)" in zone_logs[0].getMessage()
    assert "rgb=(40,50,60)" in zone_logs[1].getMessage()

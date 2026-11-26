"""ENE DDR5 RAM backend: read-only detection, deferred effect setup, shared-bus ownership.

A fake bus emulates ENE register access (pointer word-write to cmd 0x00, then byte
read 0x81 / byte write 0x01). It enforces the real allowlist so a stray write would
fail the test the same way it fails on hardware. No PawnIO, no kernel.
"""

import logging

import pytest

from rgbctl.backends import ene_dram_smbus as ene
from rgbctl.core.color import RGB
from rgbctl.core.device import DeviceWriteError
from rgbctl.hw.pawnio_smbus import RGB_WRITE_ALLOWLIST, PawnIOSMBus, WriteNotAllowed


def _swap16(v):
    return ((v & 0xFF) << 8) | ((v >> 8) & 0xFF)


class FakeENEBus:
    def __init__(self, dimms=None):
        # dimms: addr -> {register: byte}; absent addresses NACK every transaction.
        self.dimms = {a: dict(regs) for a, regs in (dimms or {}).items()}
        self.calls: list[tuple] = []
        self._ptr: dict[int, int] = {}
        self.closes = 0
        self.fail_on_reg: set[int] = set()  # byte write to these registers fails once

    def open(self):
        return True

    def close(self):
        self.closes += 1

    def _check(self, addr):
        if addr not in self.dimms:
            raise OSError(f"NACK 0x{addr:02X}")

    def write_word_data(self, addr, cmd, value):
        if addr not in RGB_WRITE_ALLOWLIST:
            raise WriteNotAllowed(hex(addr))
        self.calls.append(("w16", addr, cmd, value))
        self._check(addr)
        if cmd == 0x00:
            self._ptr[addr] = _swap16(value)

    def write_byte_data(self, addr, cmd, value):
        if addr not in RGB_WRITE_ALLOWLIST:
            raise WriteNotAllowed(hex(addr))
        self.calls.append(("w8", addr, cmd, value))
        self._check(addr)
        reg = self._ptr.get(addr)
        if reg in self.fail_on_reg:
            self.fail_on_reg.discard(reg)
            raise OSError(f"bus busy at 0x{reg:04X}")
        self.dimms[addr][reg] = value

    def read_byte_data(self, addr, cmd):
        self.calls.append(("r8", addr, cmd))
        self._check(addr)
        return self.dimms[addr].get(self._ptr.get(addr), 0x00)

    def reg_writes(self):
        """Decode recorded traffic into (addr, register, value) ENE register writes."""
        out, ptr = [], {}
        for c in self.calls:
            if c[0] == "w16" and c[2] == 0x00:
                ptr[c[1]] = _swap16(c[3])
            elif c[0] == "w8" and c[2] == 0x01:
                out.append((c[1], ptr[c[1]], c[3]))
        return out


def _dimm(name: bytes, leds: int | None = 8) -> dict[int, int]:
    regs = {ene.REG_DEVICE_NAME + i: b for i, b in enumerate(name)}
    if leds is not None:
        regs[ene.REG_CONFIG_TABLE + 2] = leds
    return regs


EFFECT_SETUP = [
    (ene.REG_DIRECT_SELECT, ene.EFFECT_MODE),
    (ene.REG_MODE, 0x01),
    (ene.REG_SPEED, 0x04),
    (ene.REG_DIRECTION, 0x00),
]


def _detect(monkeypatch, bus):
    monkeypatch.setattr(ene, "PawnIOSMBus", lambda path: bus)
    backend = ene.ENEDRAMBackend()
    return backend, backend.detect()


def test_detection_accepts_only_plausible_names_and_is_read_only(monkeypatch, caplog):
    bus = FakeENEBus({
        0x70: _dimm(b"AUDA0-E6K5-0101"),
        0x72: _dimm(b"DIMM_LED-0102" + b"\xff\xff\xff", leds=12),
        0x74: _dimm(b"A\x00"),             # one plausible byte: too weak
        0x75: _dimm(b"\x01\x02\x03\x04"),  # responds, but not a name
        0x76: _dimm(b"\xff"),              # floating bus
    })
    with caplog.at_level(logging.INFO, logger="rgbctl.ene"):
        backend, devices = _detect(monkeypatch, bus)

    assert [d.id for d in devices] == ["ene-dram-70", "ene-dram-72"]
    assert [d.zones[0].led_count for d in devices] == [8, 12]
    assert "AUDA0-E6K5-0101" in caplog.text and "DIMM_LED-0102" in caplog.text
    # Detection may only point at registers and read them — no register byte writes.
    assert bus.calls
    assert all(c[0] == "r8" and c[2] == 0x81 or c[0] == "w16" and c[2] == 0x00
               for c in bus.calls), bus.calls
    assert bus.reg_writes() == []
    # Every probed address is an allowlisted RGB controller slot.
    assert {c[1] for c in bus.calls} <= RGB_WRITE_ALLOWLIST
    backend.close()


def test_name_read_uses_per_byte_pointer_then_read():
    bus = FakeENEBus({0x70: _dimm(b"LED-0116\x00")})
    assert ene.ENEDRAMBackend()._device_name(bus, 0x70) == "LED-0116"
    expected = []
    for i in range(len(b"LED-0116") + 1):  # stops at the NUL terminator
        expected += [("w16", 0x70, 0x00, _swap16(ene.REG_DEVICE_NAME + i)),
                     ("r8", 0x70, 0x81)]
    assert bus.calls == expected


def test_name_read_caps_at_16_bytes():
    bus = FakeENEBus({0x70: _dimm(b"X" * 20)})
    assert ene.ENEDRAMBackend()._device_name(bus, 0x70) == "X" * 16
    assert sum(1 for c in bus.calls if c[0] == "r8") == 16


def test_led_count_out_of_range_falls_back_with_warning(monkeypatch, caplog):
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101", leds=0xFF)})
    with caplog.at_level(logging.WARNING, logger="rgbctl.ene"):
        _, devices = _detect(monkeypatch, bus)
    assert devices[0].zones[0].led_count == ene.DEFAULT_LED_COUNT
    assert any(r.levelno == logging.WARNING and "LED count" in r.getMessage()
               for r in caplog.records)


def test_constructor_performs_no_smbus_traffic():
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    ene.ENEDRAMDevice(bus, 0x70, 8)
    assert bus.calls == []


def test_first_apply_sets_up_effect_then_colors_then_apply():
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    dev = ene.ENEDRAMDevice(bus, 0x70, 2)
    dev.apply({"leds": RGB(10, 20, 30)}, "static", 5)

    colors = []
    for i in range(2):  # ENE order is R, B, G
        base = ene.REG_EFFECT_COLOR + i * 3
        colors += [(base, 10), (base + 1, 30), (base + 2, 20)]
    apply_ = [(ene.REG_APPLY, ene.APPLY_VAL)]
    assert [(r, v) for _, r, v in bus.reg_writes()] == EFFECT_SETUP + colors + apply_

    # Later applies skip the setup.
    bus.calls.clear()
    dev.apply({"leds": RGB(1, 2, 3)}, "static", 5)
    regs = [r for _, r, _ in bus.reg_writes()]
    assert ene.REG_DIRECT_SELECT not in regs and ene.REG_MODE not in regs
    assert regs[-1] == ene.REG_APPLY


def test_apply_never_saves_to_flash():
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    dev = ene.ENEDRAMDevice(bus, 0x70, 8)
    for mode in ("static", "breathing", "rainbow"):
        dev.apply({"leds": RGB(255, 0, 0)}, mode, 5)
    assert (ene.REG_APPLY, ene.SAVE_VAL) not in [(r, v) for _, r, v in bus.reg_writes()]


def test_failed_effect_setup_is_retried_and_reported():
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    bus.fail_on_reg = {ene.REG_SPEED}
    dev = ene.ENEDRAMDevice(bus, 0x70, 1)
    with pytest.raises(DeviceWriteError) as ei:
        dev.apply({"leds": RGB(1, 2, 3)}, "static", 5)
    assert "0x8022" in str(ei.value) and "0x70" in str(ei.value)
    assert ei.value.failed_zones == {"leds"}

    bus.calls.clear()
    dev.apply({"leds": RGB(1, 2, 3)}, "static", 5)
    assert [(r, v) for _, r, v in bus.reg_writes()][:4] == EFFECT_SETUP


def test_transport_errors_wrapped_in_device_write_error():
    # Real transport, never opened: the allowlist and the not-open check both surface
    # as DeviceWriteError with device + register context. No driver is loaded.
    blocked = ene.ENEDRAMDevice(PawnIOSMBus("/nonexistent/SmbusPIIX4.bin"), 0x50, 1)
    with pytest.raises(DeviceWriteError, match="0x8020") as ei:
        blocked.apply({"leds": RGB(1, 2, 3)}, "static", 5)
    assert isinstance(ei.value.__cause__, WriteNotAllowed)
    assert ei.value.failed_zones == {"leds"}

    unopened = ene.ENEDRAMDevice(PawnIOSMBus("/nonexistent/SmbusPIIX4.bin"), 0x70, 1)
    with pytest.raises(DeviceWriteError, match="DIMM 1") as ei:
        unopened.apply({"leds": RGB(1, 2, 3)}, "static", 5)
    assert ei.value.failed_zones == {"leds"}


def test_subset_without_led_zone_writes_nothing():
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    dev = ene.ENEDRAMDevice(bus, 0x70, 8)
    dev.apply({}, "static", 5)
    dev.apply({"other": RGB(1, 2, 3)}, "static", 5)
    assert bus.calls == []


def test_two_dimms_share_one_bus_closed_once_by_backend(monkeypatch):
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101"), 0x72: _dimm(b"AUDA0-E6K5-0101")})
    backend, devices = _detect(monkeypatch, bus)
    assert [d.id for d in devices] == ["ene-dram-70", "ene-dram-72"]
    assert devices[0]._bus is devices[1]._bus is bus

    for d in devices:
        d.close()
    assert bus.closes == 0  # devices borrow the bus

    backend.close()
    backend.close()
    assert bus.closes == 1


def test_detect_without_devices_closes_bus(monkeypatch):
    bus = FakeENEBus({})
    backend, devices = _detect(monkeypatch, bus)
    assert devices == []
    assert bus.closes == 1
    backend.close()
    assert bus.closes == 1


def test_detect_closes_bus_when_construction_raises(monkeypatch):
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})

    def boom(*a, **k):
        raise RuntimeError("construction failed")

    monkeypatch.setattr(ene, "ENEDRAMDevice", boom)
    backend = ene.ENEDRAMBackend()
    monkeypatch.setattr(ene, "PawnIOSMBus", lambda path: bus)
    with pytest.raises(RuntimeError):
        backend.detect()
    assert bus.closes == 1
    backend.close()
    assert bus.closes == 1


@pytest.mark.parametrize("reg", [ene.REG_EFFECT_COLOR + 1, ene.REG_APPLY])
def test_color_or_apply_failure_names_the_led_zone(reg):
    # The device has one zone; a failed color/apply write means that zone did not land,
    # so the engine can tell it apart from "unknown" (empty failed_zones).
    bus = FakeENEBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    dev = ene.ENEDRAMDevice(bus, 0x70, 2)
    dev.apply({"leds": RGB(1, 2, 3)}, "static", 5)  # effect setup done
    bus.fail_on_reg = {reg}
    with pytest.raises(DeviceWriteError) as ei:
        dev.apply({"leds": RGB(4, 5, 6)}, "static", 5)
    assert ei.value.failed_zones == {"leds"} == {z.key for z in dev.zones}
    assert f"0x{reg:04X}" in str(ei.value)


# --- D10/D15: a PawnIO handle opened during detect() always has an owner ---


class FakePawnIOLib:
    """PawnIOLib stand-in for a patched `ctypes.WinDLL`: open succeeds, load raises."""

    def __init__(self, load_exc):
        self.closed = []

        def pawnio_open(ph):
            ph._obj.value = 0x1234
            return 0

        def pawnio_load(handle, blob, size):
            raise load_exc

        self.pawnio_open = pawnio_open
        self.pawnio_load = pawnio_load
        self.pawnio_execute = lambda *a: 0
        self.pawnio_close = lambda h: self.closed.append(h.value) or 0


@pytest.fixture
def raising_load_lib(tmp_path, monkeypatch):
    import ctypes
    import hashlib

    blob = b"fake SmbusPIIX4 module"
    mod = tmp_path / "SmbusPIIX4.bin"
    mod.write_bytes(blob)
    (tmp_path / "SmbusPIIX4.bin.sha256").write_text(hashlib.sha256(blob).hexdigest())
    monkeypatch.setattr(ene, "default_module_path", lambda: mod)

    def install(exc):
        lib = FakePawnIOLib(exc)
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: lib, raising=False)
        return lib

    return install


def test_detect_load_crash_closes_handle_once_and_finds_nothing(raising_load_lib, caplog):
    lib = raising_load_lib(OSError("exception: access violation reading 0x0"))
    backend = ene.ENEDRAMBackend()
    with caplog.at_level(logging.WARNING, logger="rgbctl.ene"):
        assert backend.detect() == []
    assert lib.closed == [0x1234]
    assert "access violation" in caplog.text
    backend.close()
    assert lib.closed == [0x1234]


def test_detect_load_crash_through_registry(raising_load_lib, monkeypatch):
    from rgbctl.core import registry

    lib = raising_load_lib(OSError("exception: access violation reading 0x0"))
    monkeypatch.setattr(registry, "_backends", lambda: [ene.ENEDRAMBackend()])
    inventory = registry.detect()
    assert inventory.devices == [] and inventory.backends == []
    inventory.close()
    assert lib.closed == [0x1234]


def test_detect_interrupted_during_open_closes_handle_and_reraises(raising_load_lib):
    lib = raising_load_lib(KeyboardInterrupt())
    backend = ene.ENEDRAMBackend()
    with pytest.raises(KeyboardInterrupt):
        backend.detect()
    backend.close()
    assert lib.closed == [0x1234]


def test_detect_closes_bus_when_open_raises(monkeypatch):
    # Even a transport whose own open() leaks on error is released by the backend.
    class LeakyBus(FakeENEBus):
        def open(self):
            raise OSError("driver crashed mid-open")

    bus = LeakyBus({0x70: _dimm(b"AUDA0-E6K5-0101")})
    backend, devices = _detect(monkeypatch, bus)
    assert devices == [] and bus.closes == 1 and bus.calls == []
    backend.close()
    assert bus.closes == 1

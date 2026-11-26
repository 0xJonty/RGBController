"""SECURITY gate: the SMBus write allowlist must block every non-RGB address.

Verifies SECURITY §2 in hw/pawnio_smbus.py. This test gates all RAM work. A regression
here risks permanently corrupting DDR5 SPD (0x50–0x57) and bricking the system, so the
guard is verified in isolation — no kernel, no hardware, just the address check.
"""

import pytest

from rgbctl.hw.pawnio_smbus import (
    HANDLE,
    I2C_SMBUS_BYTE_DATA,
    I2C_SMBUS_READ,
    I2C_SMBUS_WORD_DATA,
    I2C_SMBUS_WRITE,
    RGB_WRITE_ALLOWLIST,
    SPD_RANGE,
    PawnIOSMBus,
    WriteNotAllowed,
)


def _bus():
    # Construct without opening the kernel driver; only the guard is exercised.
    return PawnIOSMBus(module_path="/nonexistent/SmbusPIIX4.bin")


@pytest.mark.parametrize("addr", sorted(RGB_WRITE_ALLOWLIST))
def test_rgb_addresses_pass_guard(addr):
    # Guard must NOT raise for allowed RGB controller addresses (0x70–0x77).
    _bus()._guard_write(addr)


@pytest.mark.parametrize("addr", sorted(SPD_RANGE))
def test_spd_addresses_blocked(addr):
    # The dangerous case: SPD EEPROM writes must always be blocked.
    with pytest.raises(WriteNotAllowed):
        _bus()._guard_write(addr)


@pytest.mark.parametrize("addr", [0x00, 0x10, 0x36, 0x4F, 0x58, 0x6A, 0x6F, 0x78, 0xFF])
def test_other_addresses_blocked(addr):
    with pytest.raises(WriteNotAllowed):
        _bus()._guard_write(addr)


def test_public_write_methods_enforce_guard():
    # Even without an open driver, the guard fires before any kernel call.
    bus = _bus()
    with pytest.raises(WriteNotAllowed):
        bus.write_byte_data(0x50, 0x00, 0xFF)  # SPD — must never reach the kernel
    with pytest.raises(WriteNotAllowed):
        bus.write_word_data(0x36, 0x00, 0x1234)


def test_allowlist_is_exactly_0x70_to_0x77():
    assert RGB_WRITE_ALLOWLIST == frozenset(range(0x70, 0x78))
    assert SPD_RANGE.isdisjoint(RGB_WRITE_ALLOWLIST)


# --- Finding 4: the allowlist holds inside `_xfer`, the routine that reaches the driver ---


class FakeDLL:
    """Stands in for PawnIOLib: records every driver call, touches no hardware."""

    def __init__(self, reply: int = 0x2A):
        self.executes: list[tuple[str, list[int]]] = []
        self.closes = 0
        self._reply = reply

    def pawnio_execute(self, handle, name, in_buf, in_n, out_buf, out_n, ret_n_ref):
        self.executes.append((name.decode(), list(in_buf[:in_n])))
        out_buf[0] = self._reply
        ret_n_ref._obj.value = 1  # ctypes.byref(x)._obj is x
        return 0

    def pawnio_close(self, handle):
        self.closes += 1
        return 0


def _open_bus():
    bus = _bus()
    bus._dll = FakeDLL()
    bus._handle = HANDLE(0x1234)  # pretend pawnio_open succeeded
    return bus


def test_rejected_public_write_reaches_no_driver_call():
    bus = _open_bus()
    with pytest.raises(WriteNotAllowed):
        bus.write_byte_data(0x50, 0x00, 0xFF)
    with pytest.raises(WriteNotAllowed):
        bus.write_word_data(0x50, 0x00, 0x1234)
    assert bus._dll.executes == []


def test_direct_xfer_write_to_spd_reaches_no_driver_call():
    # An internal caller bypassing the public methods is still stopped.
    bus = _open_bus()
    with pytest.raises(WriteNotAllowed):
        bus._xfer(0x50, I2C_SMBUS_WRITE, 0x00, I2C_SMBUS_BYTE_DATA, 0xFF)
    assert bus._dll.executes == []


@pytest.mark.parametrize("rw", [2, -1, 0xFF, None, True, 1.0, "1"])
def test_unknown_read_write_is_treated_as_write(rw):
    # Fail closed: anything that is not exactly I2C_SMBUS_READ must pass the allowlist.
    bus = _open_bus()
    with pytest.raises(WriteNotAllowed):
        bus._xfer(0x50, rw, 0x00, I2C_SMBUS_BYTE_DATA, 0xFF)
    assert bus._dll.executes == []


def test_unknown_read_write_to_allowed_address_is_rejected():
    bus = _open_bus()
    with pytest.raises(ValueError):
        bus._xfer(0x70, 2, 0x00, I2C_SMBUS_BYTE_DATA, 0xFF)
    assert bus._dll.executes == []


@pytest.mark.parametrize("addr", [0x150, 0x170, 0x80, -1, -0xB0])
def test_out_of_range_address_cannot_alias(addr):
    # 0x150 & 0xFF == 0x50 (SPD); 0x170 & 0xFF == 0x70 must not sneak past either.
    bus = _open_bus()
    with pytest.raises(WriteNotAllowed):
        bus.write_byte_data(addr, 0x00, 0xFF)
    with pytest.raises(WriteNotAllowed):
        bus._xfer(addr, I2C_SMBUS_WRITE, 0x00, I2C_SMBUS_BYTE_DATA, 0xFF)
    with pytest.raises(ValueError):
        bus.read_byte_data(addr, 0x81)
    assert bus._dll.executes == []


@pytest.mark.parametrize("addr", [0x70 * 1.0, "0x70", None, True, b"\x70"])
def test_non_int_address_rejected(addr):
    # 112.0 == 0x70 and hashes the same, so a bare `in` check would let it through.
    bus = _open_bus()
    with pytest.raises(WriteNotAllowed):
        bus._guard_write(addr)
    with pytest.raises(WriteNotAllowed):
        bus.write_word_data(addr, 0x00, 0x1234)
    with pytest.raises(WriteNotAllowed):
        bus._xfer(addr, I2C_SMBUS_WRITE, 0x00, I2C_SMBUS_BYTE_DATA, 0xFF)
    with pytest.raises(ValueError):
        bus.read_byte_data(addr, 0x81)
    assert bus._dll.executes == []


def test_allowed_write_issues_exactly_one_driver_call():
    bus = _open_bus()
    bus.write_word_data(0x70, 0x00, 0x2080)
    assert bus._dll.executes == [
        ("ioctl_smbus_xfer", [0x70, I2C_SMBUS_WRITE, 0x00, I2C_SMBUS_WORD_DATA, 0x2080])]


def test_allowed_read_issues_exactly_one_driver_call():
    bus = _open_bus()
    assert bus.read_byte_data(0x70, 0x81) == 0x2A
    assert bus._dll.executes == [
        ("ioctl_smbus_xfer", [0x70, I2C_SMBUS_READ, 0x81, I2C_SMBUS_BYTE_DATA, 0])]


def test_xfer_on_unopened_bus_raises_before_driver():
    bus = _bus()
    with pytest.raises(OSError):
        bus.read_byte_data(0x70, 0x81)


def test_close_is_idempotent():
    bus = _open_bus()
    dll = bus._dll
    bus.close()
    bus.close()
    assert dll.closes == 1
    with pytest.raises(OSError):  # a closed bus never reaches the driver again
        bus.read_byte_data(0x70, 0x81)
    assert dll.executes == []


# --- D10/D15: open() never leaks a PawnIO handle, whatever fails after pawnio_open ---


class FakePawnIOLib:
    """PawnIOLib stand-in returned by a patched `ctypes.WinDLL`: no DLL, no kernel.

    Plain functions stored on the instance (not bound methods) so `_setup_argtypes`
    can set `argtypes`/`restype` on them as it does on real ctypes exports.
    """

    HANDLE_VALUE = 0x1234

    def __init__(self, load=None, open_raises=None):
        self.closed: list[int | None] = []
        self.loads = 0

        def pawnio_open(ph):
            ph._obj.value = self.HANDLE_VALUE  # out-param written before any failure
            if open_raises is not None:
                raise open_raises
            return 0

        def pawnio_load(handle, blob, size):
            self.loads += 1
            if isinstance(load, BaseException):
                raise load
            return 0 if load is None else load

        def pawnio_execute(*a):
            return 0

        def pawnio_close(handle):
            self.closed.append(handle.value if hasattr(handle, "value") else handle)
            return 0

        self.pawnio_open = pawnio_open
        self.pawnio_load = pawnio_load
        self.pawnio_execute = pawnio_execute
        self.pawnio_close = pawnio_close


@pytest.fixture
def verified_module(tmp_path):
    import hashlib

    blob = b"fake SmbusPIIX4 module"
    mod = tmp_path / "SmbusPIIX4.bin"
    mod.write_bytes(blob)
    (tmp_path / "SmbusPIIX4.bin.sha256").write_text(hashlib.sha256(blob).hexdigest())
    return mod


def _install_lib(monkeypatch, lib):
    import ctypes

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: lib, raising=False)
    return lib


@pytest.mark.parametrize("exc", [OSError("exception: access violation reading 0x0"),
                                 KeyboardInterrupt()])
def test_open_closes_handle_when_pawnio_load_raises(monkeypatch, verified_module, exc):
    lib = _install_lib(monkeypatch, FakePawnIOLib(load=exc))
    bus = PawnIOSMBus(verified_module)
    with pytest.raises(type(exc)):
        bus.open()
    assert lib.loads == 1
    assert lib.closed == [FakePawnIOLib.HANDLE_VALUE]  # released exactly once
    assert not bus._handle
    bus.close()  # owner's later close is a no-op
    assert lib.closed == [FakePawnIOLib.HANDLE_VALUE]
    with pytest.raises(OSError):
        bus.read_byte_data(0x70, 0x81)


def test_open_closes_handle_when_buffer_allocation_raises(monkeypatch, verified_module):
    import ctypes

    lib = _install_lib(monkeypatch, FakePawnIOLib())

    def no_memory(*a, **k):
        raise MemoryError

    monkeypatch.setattr(ctypes, "create_string_buffer", no_memory)
    bus = PawnIOSMBus(verified_module)
    with pytest.raises(MemoryError):
        bus.open()
    assert lib.loads == 0
    assert lib.closed == [FakePawnIOLib.HANDLE_VALUE]
    bus.close()
    assert lib.closed == [FakePawnIOLib.HANDLE_VALUE]


def test_open_never_closes_out_param_of_raising_pawnio_open(monkeypatch, verified_module):
    # A raising pawnio_open may have scribbled the out-param; that value is untrusted and
    # must never reach pawnio_close (same rule as a failed-status open).
    lib = _install_lib(monkeypatch, FakePawnIOLib(open_raises=OSError("SEH")))
    bus = PawnIOSMBus(verified_module)
    with pytest.raises(OSError):
        bus.open()
    assert not bus._handle
    bus.close()
    assert lib.closed == [] and lib.loads == 0


def test_open_failed_load_status_closes_once_and_returns_false(monkeypatch, verified_module):
    lib = _install_lib(monkeypatch, FakePawnIOLib(load=0x80070005))
    bus = PawnIOSMBus(verified_module)
    assert bus.open() is False
    bus.close()
    assert lib.closed == [FakePawnIOLib.HANDLE_VALUE]


def test_open_success_keeps_handle_until_close(monkeypatch, verified_module):
    lib = _install_lib(monkeypatch, FakePawnIOLib())
    bus = PawnIOSMBus(verified_module)
    assert bus.open() is True
    assert bus._handle.value == FakePawnIOLib.HANDLE_VALUE and lib.closed == []
    bus.close()
    bus.close()
    assert lib.closed == [FakePawnIOLib.HANDLE_VALUE]


@pytest.mark.parametrize("sidecar", ["", "   \n", "\n\n"])
def test_empty_hash_sidecar_refuses_module(tmp_path, caplog, sidecar):
    # SECURITY §1: an empty pinned-hash file must fail closed with a clear reason,
    # not crash with IndexError on split()[0].
    module = tmp_path / "SmbusPIIX4.bin"
    module.write_bytes(b"\x00module")
    (tmp_path / "SmbusPIIX4.bin.sha256").write_text(sidecar)
    with caplog.at_level("ERROR", logger="rgbctl.pawnio"):
        assert PawnIOSMBus(module)._load_verified_module() is None
    assert "is empty" in caplog.text

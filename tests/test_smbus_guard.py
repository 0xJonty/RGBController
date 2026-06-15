"""SECURITY gate (plan §2): the SMBus write allowlist must block every non-RGB address.

This test gates all RAM work. A regression here risks permanently corrupting DDR5 SPD
(0x50–0x57) and bricking the system, so the guard is verified in isolation — no kernel,
no hardware, just the address check.
"""

import pytest

from rgbctl.hw.pawnio_smbus import (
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

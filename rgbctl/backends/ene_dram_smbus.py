"""ENE DDR5 DRAM RGB backend — ADATA XPG Lancer Blade (ENE/AURA-family controller).

Transport: SMBus via PawnIO on the AMD FCH (SmbusPIIX4.bin). Requires admin (kernel
port I/O). Controllers enumerate at 0x70–0x77 (slot index = addr − 0x70) — the exact
addresses the write allowlist in pawnio_smbus.py permits.

ENE register access (ported from frugalRGB ene_dram_ddr5.py): 16-bit register pointer is
written big-endian to reg 0x00 as a word, then the data byte is read from 0x81 / written
to 0x01.

Register map:
  0x8020 DIRECT_SELECT  (0x00 effect mode, 0x01 direct mode)
  0x8021 MODE           0x8022 SPEED        0x8023 DIRECTION
  0x8160 EFFECT_COLOR   (3 bytes/LED: R,G,B)
  0x80A0 APPLY          (0x01 apply, 0x02 save-to-flash)
  0x1C00 CONFIG_TABLE   (+2 = LED count)

SECURITY (plan §7): save-to-hardware (0x80A0 = 0x02) writes NVRAM flash with finite
endurance; it is never called during normal color changes — only via an explicit action.
"""

from __future__ import annotations

import logging

from ..core.color import RGB
from ..core.device import BaseDevice, Zone
from ..hw.pawnio_smbus import PawnIOSMBus, default_module_path

log = logging.getLogger("rgbctl.ene")

DDR5_ADDRS = range(0x70, 0x78)

REG_DEVICE_NAME = 0x1000
REG_CONFIG_TABLE = 0x1C00
REG_DIRECT_SELECT = 0x8020
REG_MODE = 0x8021
REG_SPEED = 0x8022
REG_DIRECTION = 0x8023
REG_EFFECT_COLOR = 0x8160
REG_APPLY = 0x80A0

DIRECT_MODE = 0x01
EFFECT_MODE = 0x00
APPLY_VAL = 0x01
SAVE_VAL = 0x02


def _swap16(v: int) -> int:
    return ((v & 0xFF) << 8) | ((v >> 8) & 0xFF)


class ENEDRAMDevice(BaseDevice):
    def __init__(self, bus: PawnIOSMBus, addr: int, num_leds: int):
        slot = addr - 0x70
        super().__init__(f"ene-dram-{addr:02x}", f"DDR5 RAM DIMM {slot} (0x{addr:02X})",
                         "SMBus", [Zone("leds", "RGB", led_count=max(1, num_leds))])
        self._bus = bus
        self._addr = addr
        self._num_leds = max(1, num_leds)
        # Effect mode with STATIC: frugalRGB shows direct mode (0x01) doesn't
        # work for ADATA XPG — use effect mode (0x00) + mode=STATIC (0x01).
        self._wreg(REG_DIRECT_SELECT, EFFECT_MODE)
        self._wreg(REG_MODE, 0x01)   # STATIC
        self._wreg(REG_SPEED, 0x04)
        self._wreg(REG_DIRECTION, 0x00)

    def _wreg(self, reg: int, value: int) -> None:
        self._bus.write_word_data(self._addr, 0x00, _swap16(reg))
        self._bus.write_byte_data(self._addr, 0x01, value)

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        color = zone_colors.get("leds")
        if color is None:
            return
        # ENE register order is R, B, G (not R, G, B) — confirmed from frugalRGB source.
        for i in range(self._num_leds):
            base = REG_EFFECT_COLOR + i * 3
            self._wreg(base + 0, color.r)
            self._wreg(base + 1, color.b)
            self._wreg(base + 2, color.g)
        self._wreg(REG_APPLY, APPLY_VAL)

    def save_to_hardware(self) -> None:
        """SECURITY §7: explicit-only. Persists current color to NVRAM flash."""
        self._wreg(REG_APPLY, SAVE_VAL)

    def close(self) -> None:
        pass  # bus owned by backend


class ENEDRAMBackend:
    name = "ene_dram_smbus"

    def __init__(self):
        self._bus: PawnIOSMBus | None = None

    def detect(self) -> list[ENEDRAMDevice]:
        bus = PawnIOSMBus(default_module_path())
        if not bus.open():
            return []  # PawnIO/module/admin missing -> graceful skip
        self._bus = bus
        devices: list[ENEDRAMDevice] = []
        for addr in DDR5_ADDRS:
            if not self._present(bus, addr):
                continue
            num = self._led_count(bus, addr)
            log.info("ENE DDR5 RGB at 0x%02X (%d LEDs)", addr, num)
            devices.append(ENEDRAMDevice(bus, addr, num))
        if not devices:
            bus.close()
            self._bus = None
        return devices

    def _present(self, bus: PawnIOSMBus, addr: int) -> bool:
        # Read the device-name region; a live ENE controller returns data.
        try:
            bus.write_word_data(addr, 0x00, _swap16(REG_DEVICE_NAME))
            val = bus.read_byte_data(addr, 0x81)
            return val not in (0x00, 0xFF)
        except Exception:
            return False

    def _led_count(self, bus: PawnIOSMBus, addr: int) -> int:
        try:
            bus.write_word_data(addr, 0x00, _swap16(REG_CONFIG_TABLE + 2))
            n = bus.read_byte_data(addr, 0x81)
            return n if 1 <= n <= 64 else 8
        except Exception:
            return 8

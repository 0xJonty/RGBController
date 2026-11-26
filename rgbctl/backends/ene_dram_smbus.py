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
  0x8160 EFFECT_COLOR   (3 bytes/LED, written in R,B,G order)
  0x80A0 APPLY          (0x01 apply, 0x02 save-to-flash)
  0x1C00 CONFIG_TABLE   (+2 = LED count)

Detection is read-mostly: it issues only register-pointer word writes (cmd 0x00) and
byte reads (0x81) to 0x70-0x77, and accepts a slot only when REG_DEVICE_NAME holds a
plausible ENE name. Effect setup is deferred to the first apply, so launching just to
inspect devices leaves the DIMMs' lighting state untouched.

SECURITY §7: save-to-hardware (0x80A0 = 0x02) writes NVRAM flash with finite
endurance; it is never called during normal color changes. It is reserved for an explicit
user action, and nothing calls it yet (the UI has no such action).
"""

from __future__ import annotations

import logging

from ..core.color import RGB
from ..core.device import BaseDevice, DeviceWriteError, Zone
from ..hw.pawnio_smbus import PawnIOSMBus, WriteNotAllowed, default_module_path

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

NAME_LEN = 16          # REG_DEVICE_NAME region size
MIN_NAME_LEN = 4       # shortest prefix accepted as a real ENE name
DEFAULT_LED_COUNT = 8
ZONE_KEY = "leds"      # the device's only zone: every register write belongs to it

# Effect mode with STATIC: frugalRGB shows direct mode (0x01) doesn't work for ADATA
# XPG — use effect mode (0x00) + mode=STATIC (0x01). Written once, on the first apply.
_EFFECT_SETUP = (
    (REG_DIRECT_SELECT, EFFECT_MODE),
    (REG_MODE, 0x01),       # STATIC
    (REG_SPEED, 0x04),
    (REG_DIRECTION, 0x00),
)


def _swap16(v: int) -> int:
    return ((v & 0xFF) << 8) | ((v >> 8) & 0xFF)


def _read_reg(bus: PawnIOSMBus, addr: int, reg: int) -> int:
    # ENE read: point at the register (word write to cmd 0x00), then read byte 0x81.
    bus.write_word_data(addr, 0x00, _swap16(reg))
    return bus.read_byte_data(addr, 0x81)


class ENEDRAMDevice(BaseDevice):
    def __init__(self, bus: PawnIOSMBus, addr: int, num_leds: int):
        # No SMBus traffic here: construction happens during detection.
        slot = addr - 0x70
        super().__init__(f"ene-dram-{addr:02x}", f"ADATA XPG DDR5 DIMM {slot + 1}",
                         "SMBus", [Zone(ZONE_KEY, "RGB", led_count=max(1, num_leds))])
        self._bus = bus  # borrowed: ENEDRAMBackend owns and closes it
        self._addr = addr
        self._num_leds = max(1, num_leds)
        self._configured = False

    def _wreg(self, reg: int, value: int) -> None:
        try:
            self._bus.write_word_data(self._addr, 0x00, _swap16(reg))
            self._bus.write_byte_data(self._addr, 0x01, value)
        except (OSError, WriteNotAllowed) as e:
            # Setup, color and apply registers all serve the single zone, so any
            # failure means that zone did not reach the hardware.
            raise DeviceWriteError(
                f"{self.name} (0x{self._addr:02X}): write of register 0x{reg:04X} "
                f"failed: {e}", failed_zones={ZONE_KEY}) from e

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        color = zone_colors.get(ZONE_KEY)
        if color is None:
            return
        if not self._configured:
            for reg, value in _EFFECT_SETUP:
                self._wreg(reg, value)
            # Only after all four land: a partial setup is retried on the next apply.
            self._configured = True
        # ENE register order is R, B, G (not R, G, B) — confirmed from frugalRGB source.
        for i in range(self._num_leds):
            base = REG_EFFECT_COLOR + i * 3
            self._wreg(base + 0, color.r)
            self._wreg(base + 1, color.b)
            self._wreg(base + 2, color.g)
        self._wreg(REG_APPLY, APPLY_VAL)

    def save_to_hardware(self) -> None:
        """SECURITY §7: explicit-only. Persists current color to NVRAM flash.

        No caller yet: the UI has no save-to-hardware action.
        """
        self._wreg(REG_APPLY, SAVE_VAL)

    def close(self) -> None:
        pass  # the bus is shared by every DIMM; ENEDRAMBackend.close() releases it


class ENEDRAMBackend:
    name = "ene_dram_smbus"

    def __init__(self):
        self._bus: PawnIOSMBus | None = None

    def detect(self) -> list[ENEDRAMDevice]:
        self.close()  # a re-detect must not leak the previous handle
        bus = PawnIOSMBus(default_module_path())
        # Until self._bus is set, nothing else can reach this handle: every way out of
        # open() other than True closes it here (close is idempotent).
        try:
            opened = bus.open()
        except Exception as e:
            bus.close()
            log.warning("PawnIO SMBus open failed: %s", e)
            return []  # same as a refused open: RAM control off, app still runs
        except BaseException:
            bus.close()
            raise
        if not opened:
            bus.close()
            return []  # PawnIO/module/admin missing -> graceful skip
        self._bus = bus
        devices: list[ENEDRAMDevice] = []
        try:
            for addr in DDR5_ADDRS:
                name = self._device_name(bus, addr)
                if name is None:
                    continue
                num = self._led_count(bus, addr)
                log.info("ENE DDR5 RGB at 0x%02X: %r (%d LEDs)", addr, name, num)
                devices.append(ENEDRAMDevice(bus, addr, num))
        except BaseException:
            self.close()
            raise
        if not devices:
            self.close()
        return devices

    def close(self) -> None:
        bus, self._bus = self._bus, None
        if bus is not None:
            bus.close()

    def _device_name(self, bus: PawnIOSMBus, addr: int) -> str | None:
        """Return the controller's name, or None when the slot is absent/implausible.

        A single non-0x00/0xFF byte is too weak a presence signal for a slot we will
        later write to, so require a readable ASCII name (e.g. "AUDA0-E6K5-0101").
        """
        name = bytearray()
        stop: int | None = None  # first non-printable byte (NUL/0xFF padding or garbage)
        try:
            for i in range(NAME_LEN):
                byte = _read_reg(bus, addr, REG_DEVICE_NAME + i)
                if not 0x20 <= byte <= 0x7E:
                    stop = byte
                    break
                name.append(byte)
        except Exception as e:
            # Absent slots NACK the first transaction; a failure mid-name is not a
            # controller we can trust, so either way the slot is skipped.
            if name:
                log.info("ENE 0x%02X skipped: name read failed after %r: %s",
                         addr, bytes(name), e)
            return None
        if len(name) < MIN_NAME_LEN:
            # The slot ACKed, so say why it was skipped (visible with -v): a real DIMM
            # with an unexpected name would otherwise vanish silently.
            log.info("ENE 0x%02X skipped: implausible name %r (stopped at %s)",
                     addr, bytes(name), "end" if stop is None else f"0x{stop:02X}")
            return None
        return name.decode("ascii")

    def _led_count(self, bus: PawnIOSMBus, addr: int) -> int:
        try:
            n = _read_reg(bus, addr, REG_CONFIG_TABLE + 2)
        except Exception as e:
            log.warning("ENE 0x%02X: LED count read failed (%s); assuming %d",
                        addr, e, DEFAULT_LED_COUNT)
            return DEFAULT_LED_COUNT
        if 1 <= n <= 64:
            return n
        log.warning("ENE 0x%02X: implausible LED count %d; assuming %d",
                    addr, n, DEFAULT_LED_COUNT)
        return DEFAULT_LED_COUNT

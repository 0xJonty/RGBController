"""ASRock GPU RGB backend — RX 9070 XT Steel Legend (Navi 48) via AMD ADLX I2C.

OpenRGB does not support this card; the protocol was reverse-engineered from SignalRGB's
"ASRock GPU.js" plugin and landed in OpenRGB MR #5225 (tested on this exact GPU).

SignalRGB uses ADLX (amdadlx64.dll) not the older ADL (atiadlxx.dll) for GPU I2C.
ADL's WriteAndReadI2C silently returns OK without touching hardware on newer RDNA GPUs.
ADLX's IADLXI2C::Write does a real wire transaction.

SignalRGB packet format (from ASRock GPU.js):
  WriteBlock(register=0, maxLen=12, packet):
    packet = [0x10, 0x00, channel, ...data]
  Color packet data = [1, R, G, B, 128, 255, 0, speed]
  Init: WriteReadBlock(0x14, 0x02) then WriteReadBlock(0x14, 0x01)

ADLX wire: Write(line=OEM, speed=100kHz, addr8=0x6C, offset=0, dataSize, data)
  offset=0 maps to SignalRGB's register=0; no count byte.

Detection:
  - Enumerate AMD ADL adapters; keep those whose PCI subvendor == 0x1849 (ASRock).
  - ADLX open_with_adl_ctx() finds the GPU by subvendor via ADLX GPU enumeration.

Channels: ARGB Header = 3, Top Side = 6, Fan = 7.
Address: 7-bit 0x36 -> 8-bit 0x6C.
"""

from __future__ import annotations

import logging

from ..core.color import RGB
from ..core.device import BaseDevice, Zone
from ..hw.adl_i2c import ADL
from ..hw import adlx_i2c

log = logging.getLogger("rgbctl.gpu")

ASROCK_SUBVENDOR = 0x1849
I2C_ADDR_8BIT = 0x6C  # 7-bit 0x36 << 1

CMD_COLOR = 0x10
MODE_DIRECT = 0x01

CHANNELS = {
    "argb": 3,   # ARGB Header
    "top": 6,    # Top Side
    "fan": 7,    # Fan
}
CHANNEL_NAMES = {"argb": "ARGB Header", "top": "Top Side", "fan": "Fan"}


def _speed_byte(speed: int) -> int:
    return max(1, min(10, speed))


class ASRockGPUDevice(BaseDevice):
    def __init__(self, adl: ADL, adl_adapter_index: int, i2c: adlx_i2c.ADLXI2C | None):
        zones = [Zone(k, CHANNEL_NAMES[k]) for k in CHANNELS]
        super().__init__("asrock-gpu", "ASRock RX 9070 XT (GPU I2C)", "GPU I2C", zones)
        self._adl = adl
        self._idx = adl_adapter_index
        self._i2c = i2c  # ADLX I2C; None = fall back to ADL (limited)
        self._initialize()

    # ------------------------------------------------------------------ wire helpers

    def _i2c_write(self, data: bytes) -> bool:
        """Write packet via ADLX (preferred) or ADL (fallback)."""
        if self._i2c is not None:
            return self._i2c.write(I2C_ADDR_8BIT, 0, data)
        return self._adl.write(self._idx, I2C_ADDR_8BIT, data)

    def _i2c_read(self, length: int) -> bytes | None:
        """Read via ADLX (preferred) or ADL (fallback)."""
        if self._i2c is not None:
            return self._i2c.read(I2C_ADDR_8BIT, 0, length)
        return self._adl.read(self._idx, I2C_ADDR_8BIT, length)

    # ------------------------------------------------------------------ protocol

    def _initialize(self) -> None:
        """Mirror SignalRGB Initialize(): 0x14 queries switch GPU from autonomous to I2C mode."""
        for subcmd in (0x02, 0x01):
            pkt = bytes([0x14, 0x00, subcmd])
            self._i2c_write(pkt)
            resp = self._i2c_read(12)
            log.info("GPU init 0x14/0x%02X resp: %s", subcmd, resp.hex() if resp else "None")

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        spd = _speed_byte(speed)
        for zkey, color in zone_colors.items():
            channel = CHANNELS.get(zkey)
            if channel is None:
                continue
            # Mirrors SignalRGB WriteBlock(register=0, maxLen=12, packet):
            #   packet = [CMD_COLOR, 0x00, channel, mode, R, G, B, 128, 255, direction, speed]
            # ADLX Write(offset=0, data=packet) — no count byte.
            pkt = bytes([
                CMD_COLOR,   # 0x10
                0x00,
                channel,
                MODE_DIRECT, # 0x01
                color.r, color.g, color.b,
                0x80,        # brightness 128
                0xFF,        # constant
                0x00,        # direction
                spd,
            ])
            ok = self._i2c_write(pkt)
            log.info("GPU zone %s rgb=(%d,%d,%d) %s",
                     zkey, color.r, color.g, color.b, "ok" if ok else "FAILED")

    def close(self) -> None:
        if self._i2c is not None:
            self._i2c.close()


class ASRockGPUBackend:
    name = "asrock_gpu_adl"

    def __init__(self):
        self._adl: ADL | None = None

    def detect(self) -> list[ASRockGPUDevice]:
        adl = ADL()
        if not adl.open():
            return []
        self._adl = adl

        asrock_adapter: int | None = None
        for ad in adl.adapters():
            if ad.subvendor == ASROCK_SUBVENDOR:
                asrock_adapter = ad.index
                break

        if asrock_adapter is None:
            adl.close()
            self._adl = None
            return []

        log.info("ASRock GPU found on ADL adapter %d — initializing ADLX I2C", asrock_adapter)
        i2c = adlx_i2c.open_with_adl_ctx(adl._ctx)
        if i2c is None:
            log.warning("ADLX I2C unavailable — ADL fallback (writes may not persist on hardware)")

        dev = ASRockGPUDevice(adl, asrock_adapter, i2c)
        return [dev]

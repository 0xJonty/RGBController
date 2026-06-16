"""ASRock GPU RGB backend — RX 9070 XT Steel Legend (Navi 48) via AMD ADL I2C.

OpenRGB does not support this card; the protocol was reverse-engineered from SignalRGB's
"ASRock GPU.js" plugin and landed in OpenRGB MR #5225 (tested on this exact GPU).

Transport: ADL (atiadlxx.dll) raw I2C via ADL2_Display_WriteAndReadI2C targeting the
primary display adapter (ADL2_Adapter_Primary_Get). OpenRGB MR 2917 confirmed ADL raw
I2C (i2c_xfer) works on RDNA4 / RX 9070 XT — the key is using the primary adapter
index, not the enumeration adapter index.

ADLX (amdadlx64.dll) was tested and rejected: IADLXI2C::IsSupported returns false on
all 4 OEM lines for address 0x6C — the OEM display I2C lines are checked for connected
display devices, not for general I2C reachability.

SignalRGB packet format (from ASRock GPU.js):
  WriteBlock(register=0, maxLen=12, packet):
    packet = [0x10, 0x00, channel, ...data]
  Color packet data = [1, R, G, B, 128, 255, 0, speed]
  Init: WriteReadBlock(0x14, 0x02) then WriteReadBlock(0x14, 0x01)

ADL wire: ADL2_Display_WriteAndReadI2C(ctx, primaryAdapter, &req)
  req.iLine=1 (OEM), req.iAddress=0x6C (8-bit), req.iOffset=0, raw data — no count byte.

Channels: Top Side = 6, Fan = 7. (ARGB Header ch3 absent on this card)
Address: 7-bit 0x36 -> 8-bit 0x6C.
"""

from __future__ import annotations

import logging
import time

from ..core.color import RGB
from ..core.device import BaseDevice, Zone
from ..hw.adl_i2c import ADL

log = logging.getLogger("rgbctl.gpu")

ASROCK_SUBVENDOR = 0x1849
I2C_ADDR_8BIT = 0x6C  # 7-bit 0x36 << 1

CMD_COLOR = 0x10
MODE_DIRECT = 0x01
# SignalRGB hardcodes speed=26 (0x1A) for direct/static mode.
SPEED_DIRECT = 26

CHANNELS = {
    "top": 6,    # Top Side
    "fan": 7,    # Fan
    # ARGB Header (ch3) omitted — no physical header on RX 9070 XT Steel Legend
}
CHANNEL_NAMES = {"top": "Top Side", "fan": "Fan"}

# Delay between zone writes — mirrors SignalRGB Render() device.pause(20).
_INTER_ZONE_DELAY = 0.020


def _speed_byte(speed: int) -> int:
    return max(1, min(10, speed))


class ASRockGPUDevice(BaseDevice):
    def __init__(self, adl: ADL):
        zones = [Zone(k, CHANNEL_NAMES[k]) for k in CHANNELS]
        super().__init__("asrock-gpu", "ASRock RX 9070 XT (GPU I2C)", "GPU I2C", zones)
        self._adl = adl
        self._initialize()

    # ------------------------------------------------------------------ protocol

    def _initialize(self) -> None:
        """Mirror SignalRGB Initialize(): 0x14 queries discover active channels."""
        for subcmd in (0x02, 0x01):
            pkt = bytes([0x14, 0x00, subcmd])
            self._adl.write(I2C_ADDR_8BIT, pkt)
            resp = self._adl.read(I2C_ADDR_8BIT, 12)
            if resp:
                channel_bits = resp[4] | (resp[5] << 8)
                log.info(
                    "GPU init 0x14/0x%02X resp: %s  channel_bits=0x%04X",
                    subcmd, resp.hex(), channel_bits,
                )
            else:
                log.warning("GPU init 0x14/0x%02X resp: None", subcmd)

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        first = True
        for zkey, color in zone_colors.items():
            channel = CHANNELS.get(zkey)
            if channel is None:
                continue
            if not first:
                time.sleep(_INTER_ZONE_DELAY)
            first = False
            # Exact SignalRGB SetChannelColor packet:
            #   WriteBlock(0x10, channelIdx, [1, R, G, B, 128, 255, 0, 26])
            # → bus.WriteBlock(0, 12, packet) with iDataSize=12; 12th byte = 0x00.
            pkt = bytes([
                CMD_COLOR,    # 0x10
                0x00,
                channel,
                MODE_DIRECT,  # 1
                color.r, color.g, color.b,
                128,          # brightness
                255,          # constant
                0,            # direction
                SPEED_DIRECT, # 26 — SignalRGB hardcoded value
                0x00,         # 12th byte — SignalRGB iDataSize=12 pads here
            ])
            ok = self._adl.write(I2C_ADDR_8BIT, pkt)
            log.info("GPU zone %s ch=%d rgb=(%d,%d,%d) %s",
                     zkey, channel, color.r, color.g, color.b, "ok" if ok else "FAILED")

    def close(self) -> None:
        pass


class ASRockGPUBackend:
    name = "asrock_gpu_adl"

    def __init__(self):
        self._adl: ADL | None = None

    def detect(self) -> list[ASRockGPUDevice]:
        adl = ADL()
        if not adl.open():
            return []
        self._adl = adl

        for ad in adl.adapters():
            if ad.subvendor == ASROCK_SUBVENDOR:
                log.info("ASRock GPU found on ADL adapter %d (primary=%d)",
                         ad.index, adl._primary)
                dev = ASRockGPUDevice(adl)
                return [dev]

        adl.close()
        self._adl = None
        return []

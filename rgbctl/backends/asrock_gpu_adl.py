"""ASRock GPU RGB backend — RX 9070 XT Steel Legend (Navi 48) via AMD ADL I2C.

OpenRGB does not support this card; the protocol was reverse-engineered from SignalRGB's
"ASRock GPU.js" plugin and landed in OpenRGB MR #5225 (tested on this exact GPU).

Detection (plan §5):
  - Enumerate AMD ADL adapters; keep those whose PCI subvendor == 0x1849 (ASRock).
  - Probe I2C address 0x36 (7-bit) — WriteQuick / zero-length write.

Control:
  - Command 0x10, subcmd = channel index.
  - Payload: [cmd, channel, mode, R, G, B, brightness, speed, direction]
  - Channels: ARGB Header = 3, Top Side = 6, Fan = 7.

Address note: ADL takes an 8-bit address; 7-bit 0x36 -> 0x6C. Confirm on hardware.
"""

from __future__ import annotations

import logging

from ..core.color import RGB
from ..core.device import BaseDevice, Zone
from ..hw.adl_i2c import ADL

log = logging.getLogger("rgbctl.gpu")

ASROCK_SUBVENDOR = 0x1849
I2C_ADDR_7BIT = 0x36
I2C_ADDR_8BIT = I2C_ADDR_7BIT << 1  # 0x6C — ADL expects 8-bit; verify on RX 9070 XT

CMD_COLOR = 0x10

# our zone key -> ASRock channel index
CHANNELS = {
    "argb": 3,   # ARGB Header
    "top": 6,    # Top Side
    "fan": 7,    # Fan
}
CHANNEL_NAMES = {"argb": "ARGB Header", "top": "Top Side", "fan": "Fan"}

# our mode name -> ASRock mode byte (0x01 direct/static; effects handled host-side)
MODE_DIRECT = 0x01


def _speed_byte(speed: int) -> int:
    return max(1, min(10, speed))


class ASRockGPUDevice(BaseDevice):
    def __init__(self, adl: ADL, adapter_index: int):
        zones = [Zone(k, CHANNEL_NAMES[k]) for k in CHANNELS]
        super().__init__("asrock-gpu", "ASRock RX 9070 XT (GPU I2C)", "GPU I2C", zones)
        self._adl = adl
        self._idx = adapter_index
        self._initialize()

    def _initialize(self) -> None:
        """Mirror SignalRGB Initialize(): send 0x14 queries to exit autonomous firmware mode."""
        # SignalRGB calls getChannelLedCounts (0x02) then getEnabledChannels (0x01).
        # These appear to switch the controller from onboard spectrum to I2C-controlled mode.
        for subcmd in (0x02, 0x01):
            inner = bytes([0x14, 0x00, subcmd])
            self._adl.write(self._idx, I2C_ADDR_8BIT, bytes([len(inner)]) + inner)
            resp = self._adl.read(self._idx, I2C_ADDR_8BIT, 12)
            log.info("GPU init 0x14/0x%02X resp: %s", subcmd, resp.hex() if resp else "None")

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        spd = _speed_byte(speed)
        for zkey, color in zone_colors.items():
            channel = CHANNELS.get(zkey)
            if channel is None:
                continue
            # SignalRGB calls bus.WriteBlock(register=0, maxLen=12, packet) where:
            #   packet = [cmd=0x10, 0x00, channel, mode, R, G, B, 0x80, 0xFF, direction, speed]
            # ADLX's WriteBlock does an SMBus block write: [register, count, data...].
            # ADL's WriteAndReadI2C with iOffset=0 maps to: [iOffset, data...] — NO count byte.
            # Hypothesis: prepend len(packet) as a count byte to match ADLX SMBus block write.
            inner = bytes([
                CMD_COLOR,   # 0x10
                0x00,        # packet[1] reserved
                channel,
                MODE_DIRECT, # 0x01
                color.r, color.g, color.b,
                0x80,        # brightness = 128
                0xFF,        # constant
                0x00,        # direction
                spd,
            ])
            payload = bytes([len(inner)]) + inner  # SMBus block write: count byte prepended
            ok = False
            for _ in range(2):  # ADL bad-write retry, then give up on this zone
                if self._adl.write(self._idx, I2C_ADDR_8BIT, payload):
                    ok = True
                    break
            verify = self._adl.read(self._idx, I2C_ADDR_8BIT, 12)
            if ok:
                log.info("GPU zone %s -> rgb=(%d,%d,%d) written | verify=%s",
                         zkey, color.r, color.g, color.b,
                         verify.hex() if verify else "None")
            else:
                log.warning("GPU zone %s write FAILED | verify=%s",
                            zkey, verify.hex() if verify else "None")

    def close(self) -> None:
        pass  # ADL lifetime owned by the backend


class ASRockGPUBackend:
    name = "asrock_gpu_adl"

    def __init__(self):
        self._adl: ADL | None = None

    def detect(self) -> list[ASRockGPUDevice]:
        adl = ADL()
        if not adl.open():
            return []
        self._adl = adl
        devices: list[ASRockGPUDevice] = []
        for ad in adl.adapters():
            if ad.subvendor != ASROCK_SUBVENDOR:
                continue
            # Identity confirmed by subvendor; probe the controller address.
            probe_data = adl.read(ad.index, I2C_ADDR_8BIT, 4)
            if probe_data is None:
                log.info("ASRock adapter %d: no RGB controller at 0x36 (read failed)", ad.index)
                continue
            log.info("ASRock GPU RGB controller found on adapter %d, id_bytes=%s",
                     ad.index, probe_data.hex())
            # Scan all I2C lines/addresses for non-zero responses — helps find real RGB controller
            log.info("ASRock GPU I2C scan starting on adapter %d ...", ad.index)
            hits = adl.scan(ad.index)
            if hits:
                for (line, addr8), data in sorted(hits.items()):
                    log.info("  I2C hit: line=0x%02X addr8=0x%02X (7bit=0x%02X) data=%s",
                             line, addr8, addr8 >> 1, data.hex())
            else:
                log.info("  I2C scan: no non-zero responses on OEM lines 1-3")
            devices.append(ASRockGPUDevice(adl, ad.index))
            break  # single GPU
        if not devices:
            adl.close()
            self._adl = None
        return devices

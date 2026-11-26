"""ASRock GPU RGB backend — RX 9070 XT Steel Legend (Navi 48) via AMD ADL I2C.

OpenRGB does not support this card; the protocol comes from SignalRGB's
"ASRock GPU.js" plugin (tested on this exact GPU).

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

Target identity: the primary adapter's card must be exactly one of SUPPORTED_CARDS
(VEN_, DEV_ and full SUBSYS_). The ASRock subvendor 0x1849 is not enough: the rig's
Ryzen iGPU (PCI\\VEN_1002&DEV_164E&SUBSYS_364E1849) carries it too.
"""

from __future__ import annotations

import logging
import threading
import time

from ..core.color import RGB
from ..core.device import BaseDevice, DeviceWriteError, Zone
from ..hw.adl_i2c import ADL, PciIdentity

log = logging.getLogger("rgbctl.gpu")

# Exact PCI identities this backend may send I2C to. Only the RX 9070 XT Steel Legend
# (PCI\VEN_1002&DEV_7550&SUBSYS_54031849) had channels 6/7 verified live. Adding a card
# requires live validation of its channels on that card first; never match by subvendor
# (0x1849) or device ID alone — other ASRock boards and the rig's iGPU share them.
RX9070XT_STEEL_LEGEND = PciIdentity(vendor=0x1002, device=0x7550, subsystem=0x54031849)
SUPPORTED_CARDS: frozenset[PciIdentity] = frozenset({RX9070XT_STEEL_LEGEND})

I2C_ADDR_8BIT = 0x6C  # 7-bit 0x36 << 1

CMD_INIT = 0x14
INIT_SUBCMDS = (0x02, 0x01)  # SignalRGB Initialize() order
INIT_RESPONSE_LEN = 12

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

# Gap between color packet writes — mirrors SignalRGB Render() device.pause(20). The
# known-good timing; also enforced across apply() calls so faster frames never pack
# writes tighter.
_INTER_ZONE_DELAY = 0.020
# Smallest sleep in the cross-apply gap loop; guarantees forward progress.
_MIN_GAP_SLEEP = 0.0005


def init_packet(subcmd: int) -> bytes:
    return bytes([CMD_INIT, 0x00, subcmd])


def color_packet(channel: int, color: RGB) -> bytes:
    """Exact SignalRGB SetChannelColor packet:
    WriteBlock(0x10, channelIdx, [1, R, G, B, 128, 255, 0, 26]) -> bus.WriteBlock(0, 12,
    packet) with iDataSize=12; the 12th byte is 0x00."""
    return bytes([
        CMD_COLOR,     # 0x10
        0x00,
        channel,
        MODE_DIRECT,   # 1
        color.r, color.g, color.b,
        128,           # brightness
        255,           # constant
        0,             # direction
        SPEED_DIRECT,  # 26 — SignalRGB hardcoded value
        0x00,          # 12th byte — SignalRGB iDataSize=12 pads here
    ])


class ASRockGPUDevice(BaseDevice):
    def __init__(self, adl: ADL):
        zones = [Zone(k, CHANNEL_NAMES[k]) for k in CHANNELS]
        super().__init__("asrock-gpu", "ASRock RX 9070 XT", "GPU I2C", zones)
        self._adl = adl  # borrowed: ASRockGPUBackend owns and closes it
        # Serializes writes so the cross-apply gap holds even with concurrent callers.
        self._lock = threading.Lock()
        # time.perf_counter() after the last color write. Not time.monotonic(): before
        # Python 3.13 it is GetTickCount64 on Windows (~15.6 ms ticks), too coarse to
        # measure a 20 ms gap.
        self._last_color_write: float | None = None
        self._initialize()

    # ------------------------------------------------------------------ protocol

    def _initialize(self) -> None:
        """Mirror SignalRGB Initialize(): 0x14 queries. Responses are informational only
        (channel_bits reads 0 on the rig; channels are hardcoded), so a failure is logged
        and detection continues — the known-good behaviour."""
        for subcmd in INIT_SUBCMDS:
            if not self._adl.write(I2C_ADDR_8BIT, init_packet(subcmd)):
                log.warning("GPU init 0x14/0x%02X write failed", subcmd)
            resp = self._adl.read(I2C_ADDR_8BIT, INIT_RESPONSE_LEN)
            if resp:
                channel_bits = resp[4] | (resp[5] << 8)
                log.info("GPU init 0x14/0x%02X resp: %s  channel_bits=0x%04X",
                         subcmd, resp.hex(), channel_bits)
            else:
                log.warning("GPU init 0x14/0x%02X read failed (no response)", subcmd)

    def _write(self, zone_colors: dict[str, RGB], mode: str, speed: int) -> None:
        failed: dict[str, int] = {}  # zone key -> channel whose ADL write returned False
        with self._lock:
            first = True
            for zkey, color in zone_colors.items():
                channel = CHANNELS.get(zkey)
                if channel is None:
                    continue
                if first:
                    self._wait_for_gap()
                else:
                    time.sleep(_INTER_ZONE_DELAY)
                first = False
                ok = self._adl.write(I2C_ADDR_8BIT, color_packet(channel, color))
                # Stamp even on failure: the transaction may still have hit the bus.
                self._last_color_write = time.perf_counter()
                # Successes at INFO (shown by -v); failures stay below WARNING because
                # the engine reports the DeviceWriteError once per state change.
                log.log(logging.INFO if ok else logging.DEBUG,
                        "GPU zone %s ch=%d rgb=(%d,%d,%d) %s",
                        zkey, channel, color.r, color.g, color.b, "ok" if ok else "FAILED")
                if not ok:
                    failed[zkey] = channel
        if failed:
            names = ", ".join(f"{k} (channel {ch})" for k, ch in failed.items())
            raise DeviceWriteError(f"{self.name}: I2C write failed for {names}",
                                   failed_zones=frozenset(failed))

    def _wait_for_gap(self) -> None:
        """Sleep out the rest of the 20 ms gap since the previous apply's last write."""
        if self._last_color_write is None:
            return
        # Loop: a short Windows sleep can return early; the gap must be a floor. Each
        # pass sleeps at least _MIN_GAP_SLEEP so a float rounding residue (remaining
        # ~1e-14) can never become a zero-progress spin.
        while (remaining := _INTER_ZONE_DELAY - (time.perf_counter() - self._last_color_write)) > 0:
            time.sleep(max(remaining, _MIN_GAP_SLEEP))

    def close(self) -> None:
        # The ADL context is shared transport owned by ASRockGPUBackend.close().
        pass


class ASRockGPUBackend:
    name = "asrock_gpu_adl"

    def __init__(self) -> None:
        self._adl: ADL | None = None

    def detect(self) -> list[ASRockGPUDevice]:
        self.close()  # one context per backend; a re-detect replaces the old one
        adl = ADL()
        if not adl.open():  # open() destroys its own context on failure
            return []
        self._adl = adl
        try:
            # SECURITY: zero I2C until the primary adapter (the only index writes go to)
            # is proven to be a supported card by exact identity. The supported card can
            # be present while the primary is another card (the rig's ASRock-subsystem
            # iGPU, or another vendor's card): that must yield no device.
            card = adl.select_target(SUPPORTED_CARDS)
            if card is None:
                self.close()
                return []
            log.info("ASRock GPU %s on primary ADL adapter %d (PCI %d:%d.%d)",
                     card.identity, card.index, card.bus, card.device, card.function)
            return [ASRockGPUDevice(adl)]
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Destroy the ADL context. Idempotent; safe after a failed/partial detect()."""
        adl, self._adl = self._adl, None
        if adl is not None:
            adl.close()

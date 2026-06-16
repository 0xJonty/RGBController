"""GPU RGB diagnostic — run on Windows with admin to probe protocol.

Tests multiple channel numbers, OEM lines, and packet variants to find
what actually makes the RX 9070 XT LEDs respond.

Usage (Windows, from repo root):
    python tests/gpu_diagnostic.py
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import c_char_p, c_int, c_void_p

ADL_OK = 0
ADL_DL_I2C_ACTIONREAD  = 0x01
ADL_DL_I2C_ACTIONWRITE = 0x02
ADL_DL_I2C_LINE_OEM  = 1
ADL_DL_I2C_LINE_OEM2 = 2
ADL_DL_I2C_LINE_OEM3 = 3

I2C_ADDR_8BIT = 0x6C  # 7-bit 0x36 << 1
ASROCK_SUBVENDOR = 0x1849
ADL_MAX_PATH = 256

_ADL_MALLOC = ctypes.CFUNCTYPE(c_void_p, c_int)

@_ADL_MALLOC
def _malloc(size):
    return ctypes.cast(ctypes.create_string_buffer(size), c_void_p).value


class AdapterInfo(ctypes.Structure):
    _fields_ = [
        ("iSize", c_int), ("iAdapterIndex", c_int),
        ("strUDID", ctypes.c_char * ADL_MAX_PATH),
        ("iBusNumber", c_int), ("iDeviceNumber", c_int),
        ("iFunctionNumber", c_int), ("iVendorID", c_int),
        ("strAdapterName", ctypes.c_char * ADL_MAX_PATH),
        ("strDisplayName", ctypes.c_char * ADL_MAX_PATH),
        ("iPresent", c_int), ("iExist", c_int),
        ("strDriverPath", ctypes.c_char * ADL_MAX_PATH),
        ("strDriverPathExt", ctypes.c_char * ADL_MAX_PATH),
        ("strPNPString", ctypes.c_char * ADL_MAX_PATH),
        ("iOSDisplayIndex", c_int),
    ]


class ADLI2C(ctypes.Structure):
    _fields_ = [
        ("iSize", c_int), ("iLine", c_int), ("iAddress", c_int),
        ("iOffset", c_int), ("iAction", c_int), ("iSpeed", c_int),
        ("iDataSize", c_int), ("pcData", c_char_p),
    ]


def _adl_write(lib, ctx, primary, line, addr8, data):
    buf = ctypes.create_string_buffer(bytes(data), max(1, len(data)))
    req = ADLI2C(
        iSize=ctypes.sizeof(ADLI2C), iLine=line, iAddress=addr8,
        iOffset=0, iAction=ADL_DL_I2C_ACTIONWRITE, iSpeed=100,
        iDataSize=len(data), pcData=ctypes.cast(buf, c_char_p),
    )
    return lib.ADL2_Display_WriteAndReadI2C(ctx, primary, ctypes.byref(req))


def _adl_read(lib, ctx, primary, line, addr8, length):
    buf = ctypes.create_string_buffer(length)
    req = ADLI2C(
        iSize=ctypes.sizeof(ADLI2C), iLine=line, iAddress=addr8,
        iOffset=0, iAction=ADL_DL_I2C_ACTIONREAD, iSpeed=100,
        iDataSize=length, pcData=ctypes.cast(buf, c_char_p),
    )
    rc = lib.ADL2_Display_WriteAndReadI2C(ctx, primary, ctypes.byref(req))
    return rc, bytes(buf[:length])


def _parse_subvendor(pnp: bytes) -> int:
    s = pnp.decode(errors="ignore").upper()
    i = s.find("SUBSYS_")
    if i < 0:
        return 0
    try:
        return int(s[i + 7:i + 15], 16) & 0xFFFF
    except ValueError:
        return 0


def main():
    print("=" * 60)
    print("IMPORTANT: Close SignalRGB (VortxEngine) before running.")
    print("If it runs in background its render loop overwrites writes.")
    print("Task Manager -> end VortxEngine.exe if it is running.")
    print("=" * 60)
    input("Press Enter when SignalRGB is closed...")

    try:
        lib = ctypes.windll.atiadlxx
    except Exception as e:
        print(f"FAIL: cannot load atiadlxx.dll: {e}")
        sys.exit(1)

    ctx = c_void_p()
    rc = lib.ADL2_Main_Control_Create(_malloc, 1, ctypes.byref(ctx))
    if rc != ADL_OK:
        print(f"FAIL: ADL2_Main_Control_Create rc={rc}")
        sys.exit(1)

    primary = c_int(-1)
    lib.ADL2_Adapter_Primary_Get(ctx, ctypes.byref(primary))
    primary_idx = primary.value
    print(f"ADL primary adapter: {primary_idx}")

    # Find ASRock adapter
    num = c_int(0)
    lib.ADL2_Adapter_NumberOfAdapters_Get(ctx, ctypes.byref(num))
    arr = (AdapterInfo * num.value)()
    lib.ADL2_Adapter_AdapterInfo_Get(ctx, arr, ctypes.sizeof(arr))
    asrock_idx = None
    for a in arr:
        sv = _parse_subvendor(a.strPNPString)
        if sv == ASROCK_SUBVENDOR:
            print(f"ASRock adapter: idx={a.iAdapterIndex} bus={a.iBusNumber}")
            asrock_idx = a.iAdapterIndex

    print()

    # ------------------------------------------------------------------ init
    print("=== INIT SEQUENCE ===")
    CHANNEL_NAMES = ["?","?","?","ARGB","?","?","Top","Fan","?","?","?"]
    for line_name, line_val in [("OEM1", 1), ("OEM2", 2), ("OEM3", 3)]:
        print(f"\n--- Line {line_name} ---")
        for subcmd in (0x02, 0x01):
            pkt = bytes([0x14, 0x00, subcmd])
            rc_w = _adl_write(lib, ctx, primary_idx, line_val, I2C_ADDR_8BIT, pkt)
            rc_r, resp = _adl_read(lib, ctx, primary_idx, line_val, I2C_ADDR_8BIT, 12)
            cb = resp[4] | (resp[5] << 8) if len(resp) >= 6 else 0
            print(f"  0x14/0x{subcmd:02X}: write_rc={rc_w} read_rc={rc_r} resp={resp.hex()} channel_bits=0x{cb:04X}")
            if cb:
                bits = [i for i in range(16) if cb & (1 << i)]
                print(f"    -> active channels: {bits} = {[CHANNEL_NAMES[b] for b in bits if b < len(CHANNEL_NAMES)]}")

    # ------------------------------------------------------------------ color brute-force (OEM1)
    print("\n=== CHANNEL BRUTE-FORCE (OEM1, red=#FF0000) ===")
    print("Trying each channel 0-10 with R=255 G=0 B=0 speed=26")
    print("Watch LEDs as each channel is written...\n")

    # Re-init
    for subcmd in (0x02, 0x01):
        _adl_write(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, bytes([0x14, 0x00, subcmd]))
        _adl_read(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, 12)
        time.sleep(0.05)

    for ch in range(11):
        pkt = bytes([0x10, 0x00, ch, 1, 255, 0, 0, 128, 255, 0, 26, 0])  # 12 bytes (iDataSize=12)
        rc_w = _adl_write(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, pkt)
        name = CHANNEL_NAMES[ch] if ch < len(CHANNEL_NAMES) else "?"
        print(f"  ch={ch:2d} ({name:10s}): write_rc={rc_w}   <- watch LEDs now")
        time.sleep(1.0)   # pause to observe

    # ------------------------------------------------------------------ confirm known channels with delay
    print("\n=== SIGNALRGB EXACT CHANNELS + DELAY (ch 3,6,7) ===")
    for subcmd in (0x02, 0x01):
        _adl_write(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, bytes([0x14, 0x00, subcmd]))
        _adl_read(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, 12)
        time.sleep(0.05)

    for ch, name, r, g, b in [(3, "ARGB", 255, 0, 0), (6, "Top", 0, 255, 0), (7, "Fan", 0, 0, 255)]:
        pkt = bytes([0x10, 0x00, ch, 1, r, g, b, 128, 255, 0, 26, 0])  # 12 bytes
        rc_w = _adl_write(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, pkt)
        print(f"  ch={ch} ({name}): rgb=({r},{g},{b}) rc={rc_w}")
        time.sleep(0.020)

    # Hold colors for 5s by re-sending every 100ms — rules out controller timeout
    print("\nHolding ch3=RED ch6=GREEN ch7=BLUE for 5s (100ms refresh loop)...")
    hold_pkts = [
        (3, bytes([0x10, 0x00, 3, 1, 255, 0, 0, 128, 255, 0, 26, 0])),
        (6, bytes([0x10, 0x00, 6, 1, 0, 255, 0, 128, 255, 0, 26, 0])),
        (7, bytes([0x10, 0x00, 7, 1, 0, 0, 255, 128, 255, 0, 26, 0])),
    ]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        for ch, pkt in hold_pkts:
            _adl_write(lib, ctx, primary_idx, ADL_DL_I2C_LINE_OEM, I2C_ADDR_8BIT, pkt)
            time.sleep(0.020)
        time.sleep(0.020)
    print("Hold complete — did LEDs show R/G/B on separate zones?")

    print("\nDiagnostic complete.")
    lib.ADL2_Main_Control_Destroy(ctx)


if __name__ == "__main__":
    main()

"""GPU RGB diagnostic — identification by default; active I2C only on explicit request.

Runs on Windows against real hardware. Not collected by pytest (filename), and importing
it performs no I/O: everything happens in main().

Usage (from repo root):
    python tests/gpu_diagnostic.py                   # identify: zero I2C transactions
    python tests/gpu_diagnostic.py --test init       # 0x14 init queries (writes + reads)
    python tests/gpu_diagnostic.py --test colors     # init, then R/G on channels 6 and 7
    python tests/gpu_diagnostic.py --test colors --channels 3 6 7

Active tests require (1) --test, (2) a verified target: the ADL primary adapter's card is
exactly one of the backend's SUPPORTED_CARDS (VEN_, DEV_ and full SUBSYS_; a subvendor
match such as ASRock 0x1849 is not enough) and (3) typing YES at the prompt. They use the
same ADL transport as the app: OEM line 1, address 0x6C, primary adapter only.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Callable, Sequence

# Script run puts tests/ on sys.path; the package lives one level up. Path math only.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from rgbctl.backends.asrock_gpu_adl import (  # noqa: E402
    CHANNELS,
    I2C_ADDR_8BIT,
    INIT_RESPONSE_LEN,
    INIT_SUBCMDS,
    SUPPORTED_CARDS,
    _INTER_ZONE_DELAY,
    color_packet,
    init_packet,
)
from rgbctl.core.color import RGB  # noqa: E402
from rgbctl.hw.adl_i2c import ADL, ADLAdapter, correlate_primary  # noqa: E402

KNOWN_CHANNELS = tuple(CHANNELS.values())  # (6, 7): Top Side, Fan
_TEST_COLORS = (RGB(255, 0, 0), RGB(0, 255, 0), RGB(0, 0, 255))


def support_status(a: ADLAdapter, supported=SUPPORTED_CARDS) -> str:
    """Why this adapter's card is or is not a supported target (by identity alone)."""
    if not a.pnp:
        return "no PNP string: identity comes from other indices at the same PCI location"
    ident = a.identity
    if ident is None:
        return "not supported: PNP string is not a complete PCI\\VEN_&DEV_&SUBSYS_ identity"
    if ident in supported:
        return f"supported: {ident}"
    why = f"not supported: {ident} is not in the supported set"
    if any(ident.subsystem & 0xFFFF == s.subsystem & 0xFFFF for s in supported):
        why += (f" (same board-partner subvendor 0x{a.subvendor:04X}, different card; "
                "adding it requires live validation of its channels)")
    return why


def print_adapters(adapters: Sequence[ADLAdapter], primary: int | None) -> None:
    print("Supported cards: " + ", ".join(sorted(map(str, SUPPORTED_CARDS))))
    print(f"{'idx':>4}  {'pci':<10} {'exist':<5}  {'ven':<4} {'dev':<4} {'subsys':<8}  pnp")
    for a in adapters:
        mark = "*" if a.index == primary else " "
        loc = "%d:%d.%d" % a.location
        print(f"{mark}{a.index:>3}  {loc:<10} {str(a.exists):<5}  "
              f"{a.vendor:04X} {a.device_id:04X} {a.subsystem:08X}  {a.pnp}")
        print(f"      -> {support_status(a)}")
    print("(* = ADL primary display adapter)")


def identify(adl: ADL) -> ADLAdapter | None:
    """Report the enumeration and whether the primary is a supported card. No I2C."""
    primary = adl.primary
    adapters = adl.adapters()
    print(f"ADL primary adapter: {primary}")
    print_adapters(adapters, primary)
    if primary is None:
        return None
    card, reason = correlate_primary(adapters, primary, SUPPORTED_CARDS)
    if card is None:
        print(f"NOT VERIFIED: {reason}")
    else:
        print(f"VERIFIED: primary adapter {card.index} is a supported card {card.identity} "
              f"(PCI {'%d:%d.%d' % card.location})")
    return card


def run_init(adl: ADL) -> None:
    for subcmd in INIT_SUBCMDS:
        ok = adl.write(I2C_ADDR_8BIT, init_packet(subcmd))
        resp = adl.read(I2C_ADDR_8BIT, INIT_RESPONSE_LEN)
        bits = (resp[4] | (resp[5] << 8)) if resp else 0
        print(f"  0x14/0x{subcmd:02X}: write={'ok' if ok else 'FAILED'} "
              f"resp={resp.hex() if resp else None} channel_bits=0x{bits:04X}")


def run_colors(adl: ADL, channels: Sequence[int]) -> None:
    for i, ch in enumerate(channels):
        if i:
            time.sleep(_INTER_ZONE_DELAY)  # known-good gap between color packets
        c = _TEST_COLORS[i % len(_TEST_COLORS)]
        ok = adl.write(I2C_ADDR_8BIT, color_packet(ch, c))
        print(f"  ch={ch:2d} rgb=({c.r},{c.g},{c.b}) {'ok' if ok else 'FAILED'}")
    print("Check which zone shows which color.")


def _channel(v: str) -> int:
    ch = int(v, 0)
    if not 0 <= ch <= 15:  # channel_bits is a 16-bit mask
        raise argparse.ArgumentTypeError("channel must be 0-15")
    return ch


def main(argv: Sequence[str] | None = None, input_fn: Callable[[str], str] = input) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--test", choices=("init", "colors"),
                   help="active I2C test (default: identification only, no I2C)")
    p.add_argument("--channels", type=_channel, nargs="+",
                   help="color test channels (default: known channels 6 7)")
    args = p.parse_args(argv)
    if args.channels and args.test != "colors":
        p.error("--channels requires --test colors")

    adl = ADL()
    if not adl.open():
        print("FAIL: ADL unavailable (DLL missing, context create or primary lookup failed)")
        return 1
    try:
        card = identify(adl)
        if args.test is None:
            return 0 if card else 2
        if card is None:
            print("Refusing active test: target not verified.")
            return 2

        channels = tuple(args.channels or KNOWN_CHANNELS)
        print("=" * 60)
        print("IMPORTANT: Close SignalRGB (VortxEngine) before running.")
        print("If it runs in background its render loop overwrites writes.")
        print("Task Manager -> end VortxEngine.exe if it is running.")
        print("=" * 60)
        print(f"About to write to ADL adapter {card.index}, OEM line 1, "
              f"address 0x{I2C_ADDR_8BIT:02X}:")
        print(f"  init: {', '.join(init_packet(s).hex(' ') for s in INIT_SUBCMDS)}")
        if args.test == "colors":
            print(f"  colors on channel(s) {', '.join(map(str, channels))}")
        if input_fn("Type YES to proceed: ").strip() != "YES":
            print("Aborted.")
            return 1
        # Re-verify immediately before the first write; this also enables I2C.
        if adl.select_target(SUPPORTED_CARDS) is None:
            print("Refusing active test: target no longer verified.")
            return 2

        print("=== INIT SEQUENCE ===")
        run_init(adl)
        if args.test == "colors":
            print("=== COLORS ===")
            run_colors(adl, channels)
        return 0
    finally:
        adl.close()


if __name__ == "__main__":
    sys.exit(main())

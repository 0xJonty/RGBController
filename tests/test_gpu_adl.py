"""Hardware-free regression tests for the ASRock GPU stack (ADL I2C transport + backend).

A recording fake stands in for atiadlxx.dll, so these check the exact known-good wire
transcript (CLAUDE.md "GPU RGB — SOLVED") and that every unverified target gets zero I2C.
"""

from __future__ import annotations

import ctypes
import gc
import importlib.util
import logging
from dataclasses import dataclass
from pathlib import Path

import pytest

from rgbctl.backends import asrock_gpu_adl as gpu
from rgbctl.core.color import RGB
from rgbctl.core.device import DeviceWriteError
from rgbctl.hw import adl_i2c
from rgbctl.hw.adl_i2c import ADL, ADLI2C, AdapterInfo, PciIdentity, correlate_primary

# The rig's ADL enumeration, verbatim as captured on Windows (gpu_diagnostic identify
# mode, zero I2C). Each card exposes five ADL indices at one PCI location; indices after
# a card's first append &02..&05 to its instance path. Both cards carry ASRock's 0x1849.
#   (index, bus, device, function, strPNPString)
RIG_TABLE = [
    (0, 115, 0, 0, r"PCI\VEN_1002&DEV_164E&SUBSYS_364E1849&REV_C7\4&16012499&0&0041"),
    (1, 115, 0, 0, r"PCI\VEN_1002&DEV_164E&SUBSYS_364E1849&REV_C7\4&16012499&0&0041&02"),
    (2, 115, 0, 0, r"PCI\VEN_1002&DEV_164E&SUBSYS_364E1849&REV_C7\4&16012499&0&0041&03"),
    (3, 115, 0, 0, r"PCI\VEN_1002&DEV_164E&SUBSYS_364E1849&REV_C7\4&16012499&0&0041&04"),
    (4, 115, 0, 0, r"PCI\VEN_1002&DEV_164E&SUBSYS_364E1849&REV_C7\4&16012499&0&0041&05"),
    (5, 3, 0, 0, r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0\6&31E3CDBB&0&00000009"),
    (6, 3, 0, 0, r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0\6&31E3CDBB&0&00000009&02"),
    (7, 3, 0, 0, r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0\6&31E3CDBB&0&00000009&03"),
    (8, 3, 0, 0, r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0\6&31E3CDBB&0&00000009&04"),
    (9, 3, 0, 0, r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0\6&31E3CDBB&0&00000009&05"),
]
IGPU_INDICES = range(0, 5)  # Ryzen iGPU, PCI 115:0.0
DGPU_INDICES = range(5, 10)  # RX 9070 XT Steel Legend, PCI 3:0.0
IGPU_INDEX = 0  # the index a fallback-to-0 would hit
# Primary is not fixed: 7 since a restart on 2026-11-26, 5 when the protocol was validated.
RIG_PRIMARY = 7
ASROCK_PNP = RIG_TABLE[5][4]  # RX 9070 XT, first index
IGPU_PNP = RIG_TABLE[0][4]  # Ryzen iGPU, first index
OTHER_PNP = r"PCI\VEN_1002&DEV_744C&SUBSYS_471E1DA2&REV_C8"  # non-ASRock board partner
WRITE, READ = adl_i2c.ADL_DL_I2C_ACTIONWRITE, adl_i2c.ADL_DL_I2C_ACTIONREAD
INIT_RESP = bytes([0x14, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


@dataclass
class FakeAdapter:
    index: int
    bus: int
    pnp: str | bytes  # bytes are copied verbatim into strPNPString
    exist: int = 1
    device: int = 0
    function: int = 0


class FakeClock:
    """Replaces the backend's `time`: sleeps advance a virtual clock and are recorded."""

    def __init__(self) -> None:
        # 0.0, not a large offset: at 1000.0 a sub-ulp sleep would not advance the clock.
        self.now = 0.0
        self.sleeps: list[float] = []

    def perf_counter(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


class FakeADLDLL:
    """Recording atiadlxx.dll: populates byref outputs/arrays and logs every call."""

    def __init__(self, adapters, primary=RIG_PRIMARY, clock: FakeClock | None = None):
        self.adapters = adapters
        self.primary = primary  # None -> Primary_Get fails
        self.primary_rc = 0
        self.clock = clock
        self.calls: list[str] = []
        self.i2c: list[dict] = []
        self.fail_channels: set[int] = set()
        self.raise_on_i2c = False
        self.callback = None
        self.blocks: list[int] = []
        self.destroyed: list[int | None] = []

    def ADL2_Main_Control_Create(self, callback, enum_connected, ctx_ref):
        self.calls.append("Create")
        self.callback = callback
        # ADL allocates output buffers through the callback; size 0 must still work.
        self.blocks = [callback(64), callback(0)]
        ctx_ref._obj.value = 0xADC0
        return 0

    def ADL2_Main_Control_Destroy(self, ctx):
        self.calls.append("Destroy")
        self.destroyed.append(ctx.value)
        return 0

    def ADL2_Adapter_Primary_Get(self, ctx, out_ref):
        self.calls.append("Primary_Get")
        if self.primary is None:
            return -1
        out_ref._obj.value = self.primary
        return self.primary_rc

    def ADL2_Adapter_NumberOfAdapters_Get(self, ctx, out_ref):
        self.calls.append("NumberOfAdapters_Get")
        out_ref._obj.value = len(self.adapters)
        return 0

    def ADL2_Adapter_AdapterInfo_Get(self, ctx, arr, size):
        self.calls.append("AdapterInfo_Get")
        assert size == ctypes.sizeof(AdapterInfo) * len(self.adapters)
        for slot, a in zip(arr, self.adapters):
            slot.iSize = ctypes.sizeof(AdapterInfo)
            slot.iAdapterIndex = a.index
            slot.iBusNumber = a.bus
            slot.iDeviceNumber = a.device
            slot.iFunctionNumber = a.function
            slot.iExist = a.exist
            slot.iVendorID = 1002  # ADL quirk: decimal, not 0x1002
            slot.strPNPString = a.pnp if isinstance(a.pnp, bytes) else a.pnp.encode("ascii")
        return 0

    def ADL2_Display_WriteAndReadI2C(self, ctx, adapter, req_ref):
        self.calls.append("I2C")
        if self.raise_on_i2c:
            raise OSError("fake driver fault")
        req = req_ref._obj
        ptr = ctypes.c_void_p.from_address(ctypes.addressof(req) + ADLI2C.pcData.offset).value
        rec = dict(adapter=adapter, ctx=ctx.value, line=req.iLine, addr=req.iAddress,
                   offset=req.iOffset, action=req.iAction, speed=req.iSpeed,
                   size=req.iDataSize, isize=req.iSize,
                   t=self.clock.now if self.clock else None)
        if req.iAction == WRITE:
            rec["data"] = ctypes.string_at(ptr, req.iDataSize)
        else:
            ctypes.memmove(ptr, INIT_RESP, min(req.iDataSize, len(INIT_RESP)))
        self.i2c.append(rec)
        if req.iAction == WRITE and len(rec["data"]) == 12 and rec["data"][2] in self.fail_channels:
            return -1
        return 0


def rig(*extra: FakeAdapter, dgpu=None) -> list[FakeAdapter]:
    """The rig's exact enumeration (RIG_TABLE): indices 0-4 are the Ryzen iGPU at PCI
    115:0.0 (also ASRock subsystem 0x1849), 5-9 the RX 9070 XT at 3:0.0. The default
    primary is RIG_PRIMARY (7). rig()[i].index == i. `dgpu`, if given, maps each dGPU
    index's PNP string to its replacement (str, or raw bytes for strPNPString)."""
    out = []
    for index, bus, device, function, pnp in RIG_TABLE:
        if dgpu is not None and index in DGPU_INDICES:
            pnp = dgpu(pnp)
        out.append(FakeAdapter(index, bus, pnp, device=device, function=function))
    return [*out, *extra]


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(gpu, "time", c)
    return c


@pytest.fixture
def install(monkeypatch, clock):
    """install(adapters, primary) -> FakeADLDLL served by ctypes.WinDLL."""
    loads: list[tuple[str, int | None]] = []

    def _install(adapters, primary=RIG_PRIMARY) -> FakeADLDLL:
        fake = FakeADLDLL(adapters, primary, clock)

        def windll(name, winmode=None):
            loads.append((name, winmode))
            return fake

        monkeypatch.setattr(ctypes, "WinDLL", windll, raising=False)
        fake.loads = loads
        return fake

    return _install


def _packet(ch: int, r: int, g: int, b: int) -> bytes:
    return bytes([0x10, 0x00, ch, 1, r, g, b, 128, 255, 0, 26, 0x00])


# --------------------------------------------------------------------------- (a) rig


def test_rig_fixture_is_the_captured_enumeration():
    adapters = rig()
    assert [a.index for a in adapters] == list(range(10))
    assert [(a.bus, a.device, a.function) for a in adapters] == [(115, 0, 0)] * 5 + [(3, 0, 0)] * 5
    assert {a.pnp.split("\\")[1] for a in adapters if a.index in IGPU_INDICES} == {
        "VEN_1002&DEV_164E&SUBSYS_364E1849&REV_C7"}
    assert {a.pnp.split("\\")[1] for a in adapters if a.index in DGPU_INDICES} == {
        "VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0"}
    for first, inst in ((0, "4&16012499&0&0041"), (5, "6&31E3CDBB&0&00000009")):
        assert [a.pnp.split("\\")[2] for a in adapters[first:first + 5]] == [
            inst, inst + "&02", inst + "&03", inst + "&04", inst + "&05"]


@pytest.mark.parametrize("primary", DGPU_INDICES)
def test_known_good_rig_transcript(install, clock, primary):
    # Any of the 9070 XT's five indices may be primary (5 when validated, 7 now).
    fake = install(rig(), primary=primary)
    backend = gpu.ASRockGPUBackend()
    devices = backend.detect()
    assert len(devices) == 1
    assert fake.loads == [("atiadlxx.dll", 0x800)]

    # Init: write [14 00 02] / read 12 / write [14 00 01] / read 12 — no delays.
    assert [(r["action"], r.get("data"), r["size"]) for r in fake.i2c] == [
        (WRITE, b"\x14\x00\x02", 3), (READ, None, 12),
        (WRITE, b"\x14\x00\x01", 3), (READ, None, 12),
    ]
    assert clock.sleeps == []

    devices[0].apply({"top": RGB(255, 0, 0), "fan": RGB(0, 255, 0)}, "static", 5)
    # Byte-identical to the known-good transcript, every transaction on the primary index.
    assert [(r["adapter"], r["line"], r["addr"], r["offset"], r["action"], r["speed"],
             r["size"], r["isize"], r.get("data")) for r in fake.i2c] == [
        (primary, 1, 0x6C, 0, act, 100, size, ctypes.sizeof(ADLI2C), data)
        for act, size, data in [
            (WRITE, 3, bytes.fromhex("140002")), (READ, 12, None),
            (WRITE, 3, bytes.fromhex("140001")), (READ, 12, None),
            (WRITE, 12, bytes.fromhex("10000601ff000080ff001a00")),  # ch6 Top Side
            (WRITE, 12, bytes.fromhex("1000070100ff0080ff001a00")),  # ch7 Fan
        ]]
    assert {r["adapter"] for r in fake.i2c} == {primary}
    assert clock.sleeps == [0.020]
    assert fake.i2c[5]["t"] - fake.i2c[4]["t"] == pytest.approx(0.020)

    backend.close()
    assert fake.calls.count("Destroy") == 1


def test_every_i2c_transaction_uses_known_good_target(install):
    fake = install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    dev.apply({"top": RGB(9, 9, 9), "fan": RGB(8, 8, 8)}, "static", 5)
    assert len(fake.i2c) == 6
    for r in fake.i2c:
        assert (r["adapter"], r["line"], r["addr"], r["offset"], r["speed"]) == (
            RIG_PRIMARY, 1, 0x6C, 0, 100)
        assert r["isize"] == ctypes.sizeof(ADLI2C)
        assert r["ctx"] == 0xADC0


def test_subset_apply_writes_only_requested_zone(install, clock):
    fake = install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    fake.i2c.clear()
    dev.apply({"fan": RGB(7, 7, 7)}, "static", 5)
    assert [r["data"] for r in fake.i2c] == [_packet(7, 7, 7, 7)]


# --------------------------------------------------------------------------- (b)-(d) target


def test_mixed_gpu_primary_not_asrock_gives_no_device(install, caplog):
    # ASRock card present on bus 3 but the primary (5) is another vendor's card on bus 12.
    fake = install([FakeAdapter(0, 3, ASROCK_PNP), FakeAdapter(1, 3, ASROCK_PNP),
                    FakeAdapter(5, 12, OTHER_PNP), FakeAdapter(6, 12, OTHER_PNP)], primary=5)
    with caplog.at_level(logging.WARNING, logger="rgbctl.adl"):
        assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == []
    assert fake.calls.count("Destroy") == 1
    assert any("not the primary" in r.getMessage() for r in caplog.records)


def test_real_rig_pair_dgpu_primary_detected(install):
    # Both ASRock-subsystem cards enumerated, every index a complete identity; the 9070 XT
    # (default primary 7) is the one device.
    fake = install(rig())
    idents = {i: _entry(a.index, a.pnp, a.bus).identity for i, a in enumerate(fake.adapters)}
    assert {idents[i] for i in IGPU_INDICES} == {PciIdentity(0x1002, 0x164E, 0x364E1849)}
    assert {idents[i] for i in DGPU_INDICES} == {gpu.RX9070XT_STEEL_LEGEND}
    (dev,) = gpu.ASRockGPUBackend().detect()
    dev.apply({"top": RGB(1, 2, 3), "fan": RGB(4, 5, 6)}, "static", 5)
    assert {r["adapter"] for r in fake.i2c} == {RIG_PRIMARY}
    assert [r.get("data") for r in fake.i2c] == [
        b"\x14\x00\x02", None, b"\x14\x00\x01", None,
        _packet(6, 1, 2, 3), _packet(7, 4, 5, 6)]


@pytest.mark.parametrize("primary", IGPU_INDICES)
def test_igpu_primary_with_9070xt_present_gives_no_device(install, caplog, primary):
    # D9: primary display moved to the Ryzen iGPU, whose SUBSYS also ends in 1849.
    fake = install(rig(), primary=primary)
    with caplog.at_level(logging.INFO, logger="rgbctl.adl"):
        assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == [] and "I2C" not in fake.calls
    assert fake.calls.count("Destroy") == 1
    (rec,) = [r for r in caplog.records if "refused" in r.getMessage()]
    assert rec.levelno == logging.WARNING
    msg = rec.getMessage()
    assert "supported card at 3:0.0 is not the primary" in msg and "164E" in msg
    assert f"primary adapter {primary} at 115:0.0" in msg


@pytest.mark.parametrize("pnp", [
    r"PCI\VEN_1002&DEV_7550&SUBSYS_54021849&REV_C0",  # same GPU, other ASRock subdevice
    r"PCI\VEN_1002&DEV_7480&SUBSYS_74801849&REV_C0",  # other ASRock Radeon
    r"PCI\VEN_1002&DEV_7551&SUBSYS_54031849&REV_C0",  # other device, same SUBSYS
    r"PCI\VEN_10DE&DEV_7550&SUBSYS_54031849&REV_A1",  # other vendor, same DEV/SUBSYS
])
def test_unvalidated_asrock_card_primary_gives_no_device(install, caplog, pnp):
    fake = install(rig(dgpu=lambda _: pnp))
    with caplog.at_level(logging.INFO, logger="rgbctl.adl"):
        assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == [] and "I2C" not in fake.calls
    assert any("not a supported card" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("pnp", [
    "",
    r"PCI\VEN_1002&DEV_7550&REV_C0",                       # no SUBSYS
    r"PCI\VEN_1002&SUBSYS_54031849&REV_C0",                # no DEV
    r"PCI\DEV_7550&SUBSYS_54031849&REV_C0",                # no VEN
    r"PCI\VEN_1002&DEV_7550&SUBSYS_5403184&REV_C0",        # truncated
    r"PCI\VEN_1002&DEV_7550&SUBSYS_540318490&REV_C0",      # over-long
    r"PCI\VEN_1002&DEV_7550&SUBSYS_5403184G&REV_C0",       # non-hex
    r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&SUBSYS_54021849",  # duplicate key
    r"PCI\VEN_1002&DEV_7550&XSUBSYS_54031849&REV_C0",      # key inside another key
    r"VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0",            # no PCI\ prefix
    r"USB\VEN_1002&DEV_7550&SUBSYS_54031849",              # not PCI
])
def test_malformed_primary_pnp_gives_no_device(install, pnp):
    fake = install(rig(dgpu=lambda _: pnp))
    assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == [] and "I2C" not in fake.calls


@pytest.mark.parametrize("garbled", [RIG_PRIMARY, 8])  # the primary itself, a sibling
def test_garbled_index_on_primary_card_refuses(install, caplog, garbled):
    adapters = rig()
    adapters[garbled].pnp = r"PCI\VEN_1002&DEV_7550&SUBSYS_5403184&REV_C0"
    fake = install(adapters)
    with caplog.at_level(logging.INFO, logger="rgbctl.adl"):
        assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == []
    assert any(r.levelno == logging.WARNING and "not a complete" in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("old,new", [
    (b"SUBSYS_54031849", b"SUBSYS_5403\xff1849"),      # invalid UTF-8: errors="ignore" dropped it
    (b"SUBSYS_54031849", b"SUBSYS_5403\x801849"),      # lone continuation byte
    (b"SUBSYS_54031849", b"SUBSYS_5403\xc2\xa01849"),  # valid UTF-8 (NBSP)
    (b"&SUBSYS_", b"&\xc5\xbfUBSYS_"),                 # U+017F: str.upper() folds it to 'S'
    (b"PCI\\", b"PC\xc4\xb1\\"),                       # U+0131: str.upper() folds it to 'I'
    (b"VEN_1002", b"VEN_10\xff02"),
    (b"DEV_7550", b"DEV_75\xff50"),
])
def test_non_ascii_in_hardware_id_gives_no_device(install, caplog, old, new):
    # The byte is on every dGPU sibling, so no index can vouch for the card.
    fake = install(rig(dgpu=lambda p: p.encode("ascii").replace(old, new, 1)))
    assert all(new in a.pnp for a in fake.adapters if a.index in DGPU_INDICES)
    with caplog.at_level(logging.INFO, logger="rgbctl.adl"):
        assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == [] and "I2C" not in fake.calls
    assert fake.calls.count("Destroy") == 1
    assert any(r.levelno == logging.WARNING and "not a complete" in r.getMessage()
               for r in caplog.records)


def test_adapters_decode_pnp_as_ascii_with_replacement(install):
    raw = ASROCK_PNP.encode("ascii").replace(b"54031849", b"5403\xff1849")
    install([FakeAdapter(RIG_PRIMARY, 3, raw)])
    adl = ADL()
    assert adl.open()
    (a,) = adl.adapters()
    assert a.pnp == ASROCK_PNP.replace("54031849", "5403\ufffd1849")
    assert a.subsystem == 0 and a.identity is None and a.malformed
    adl.close()


def test_non_ascii_in_instance_path_is_harmless(install):
    fake = install(rig(dgpu=lambda p: p.encode("ascii").replace(b"\\6&31E3", b"\\6&\xff31E3")))
    (dev,) = gpu.ASRockGPUBackend().detect()
    dev.apply({"top": RGB(1, 2, 3)}, "static", 5)
    assert {r["adapter"] for r in fake.i2c} == {RIG_PRIMARY}
    assert fake.i2c[-1]["data"] == _packet(6, 1, 2, 3)


def test_primary_missing_from_enumeration_gives_no_device(install, caplog):
    fake = install(rig(), primary=10)  # one past the last enumerated index
    with caplog.at_level(logging.WARNING, logger="rgbctl.adl"):
        assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == []
    assert any(r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.parametrize("primary,rc", [(None, -1), (-1, 0)])
def test_primary_lookup_failure_no_fallback(install, primary, rc):
    fake = install(rig(), primary=primary)
    fake.primary_rc = rc
    adl = ADL()
    assert adl.open() is False
    assert adl.primary is None and adl.target is None
    assert fake.calls == ["Create", "Primary_Get", "Destroy"]  # context destroyed
    assert fake.i2c == []
    # Nothing can reach index 0 (or anything) afterwards.
    assert adl.write(0x6C, b"\x00") is False
    assert gpu.ASRockGPUBackend().detect() == []
    assert fake.i2c == []


def test_multiple_indices_per_card_primary_found(install):
    # Old bus-dedup kept only the first index (5) for bus 3; primary 7 must still be
    # correlated.
    fake = install(rig(FakeAdapter(10, 12, OTHER_PNP)))
    (dev,) = gpu.ASRockGPUBackend().detect()
    dev.apply({"top": RGB(1, 1, 1)}, "static", 5)
    assert {r["adapter"] for r in fake.i2c} == {RIG_PRIMARY}


def _entry(index, pnp, bus=3):
    return adl_i2c.ADLAdapter(
        index=index, bus=bus, device=0, function=0, exists=True,
        vendor=adl_i2c._parse_pnp_hex(pnp, "VEN_", 4),
        device_id=adl_i2c._parse_pnp_hex(pnp, "DEV_", 4),
        subsystem=adl_i2c._parse_pnp_hex(pnp, "SUBSYS_", 8), pnp=pnp)


def test_correlation_uses_siblings_when_primary_has_no_subsys():
    entries = [_entry(5, ASROCK_PNP), _entry(RIG_PRIMARY, "")]
    entry, _ = correlate_primary(entries, RIG_PRIMARY, gpu.SUPPORTED_CARDS)
    assert entry is not None and entry.index == RIG_PRIMARY
    # Conflicting siblings: refuse rather than guess.
    entries.append(_entry(8, OTHER_PNP))
    entry, reason = correlate_primary(entries, RIG_PRIMARY, gpu.SUPPORTED_CARDS)
    assert entry is None and "conflicting" in reason


def test_pnp_parsing_is_strict():
    assert adl_i2c._parse_pnp_hex(ASROCK_PNP, "SUBSYS_", 8) == 0x54031849
    assert adl_i2c._parse_pnp_hex(ASROCK_PNP, "VEN_", 4) == 0x1002
    assert adl_i2c._parse_pnp_hex(ASROCK_PNP, "DEV_", 4) == 0x7550
    assert adl_i2c._parse_pnp_hex(r"PCI\VEN_1002&SUBSYS_1849", "SUBSYS_", 8) == 0
    assert adl_i2c._parse_pnp_hex(r"SUBSYS_1_849_00", "SUBSYS_", 8) == 0
    # Hardware-ID form without the instance path parses the same.
    bare = r"PCI\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0"
    assert _entry(0, bare).identity == _entry(0, ASROCK_PNP).identity == gpu.RX9070XT_STEEL_LEGEND
    # Over-long field: the old prefix parse took the first 8 digits.
    assert adl_i2c._parse_pnp_hex(r"PCI\VEN_1002&SUBSYS_540318490", "SUBSYS_", 8) == 0
    # Key embedded in another key: the old substring search matched it.
    assert adl_i2c._parse_pnp_hex(r"PCI\VEN_1002&XSUBSYS_54031849", "SUBSYS_", 8) == 0
    # Instance-path tokens are never read as hardware-ID fields.
    assert adl_i2c._parse_pnp_hex(r"PCI\VEN_1002&DEV_7550\SUBSYS_54031849", "SUBSYS_", 8) == 0


def test_rig_identities_parse_exactly():
    assert _entry(0, ASROCK_PNP).identity == PciIdentity(0x1002, 0x7550, 0x54031849)
    igpu = _entry(IGPU_INDEX, IGPU_PNP, bus=115)
    assert igpu.identity == PciIdentity(0x1002, 0x164E, 0x364E1849)
    assert igpu.subvendor == 0x1849  # same board partner as the dGPU
    assert igpu.identity not in gpu.SUPPORTED_CARDS
    assert gpu.SUPPORTED_CARDS == {(0x1002, 0x7550, 0x54031849)}


def test_transport_refuses_until_target_verified(install):
    fake = install(rig())
    adl = ADL()
    assert adl.open() and adl.primary == RIG_PRIMARY
    assert adl.write(0x6C, b"\x14\x00\x02") is False
    assert adl.read(0x6C, 12) is None
    assert "I2C" not in fake.calls
    with pytest.raises(TypeError):
        adl.select_target(0x1849)  # a bare subvendor is not an identity set
    assert adl.target is None and "I2C" not in fake.calls
    assert adl.select_target(gpu.SUPPORTED_CARDS).index == RIG_PRIMARY
    assert adl.target == RIG_PRIMARY
    assert adl.write(0x6C, b"\x14\x00\x02") is True
    adl.close()
    assert adl.target is None
    assert adl.write(0x6C, b"\x14\x00\x02") is False
    assert fake.calls.count("I2C") == 1


# --------------------------------------------------------------------------- (e) failures


def test_write_failure_attempts_all_zones_then_raises(install, caplog):
    fake = install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    fake.i2c.clear()
    fake.fail_channels = {6}
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(DeviceWriteError, match=r"top \(channel 6\)") as ei:
            dev.apply({"top": RGB(1, 2, 3), "fan": RGB(4, 5, 6)}, "static", 5)
    assert "fan" not in str(ei.value)
    assert ei.value.failed_zones == frozenset({"top"})  # fan reached the hardware
    assert [r["data"][2] for r in fake.i2c] == [6, 7]  # fan still written
    # Per-call transport failures stay below WARNING (engine reports once per change).
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    failed = [r for r in caplog.records if r.getMessage().endswith("FAILED")]
    assert [r.getMessage() for r in failed] == ["GPU zone top ch=6 rgb=(1,2,3) FAILED"]


def test_write_failure_names_every_failed_zone(install):
    fake = install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    fake.fail_channels = {6, 7}
    with pytest.raises(DeviceWriteError) as ei:
        dev.apply({"top": RGB(1, 2, 3), "fan": RGB(4, 5, 6)}, "static", 5)
    assert ei.value.failed_zones == frozenset({"top", "fan"})
    fake.fail_channels = {7}
    with pytest.raises(DeviceWriteError) as ei:
        dev.apply({"fan": RGB(4, 5, 6)}, "static", 5)
    assert ei.value.failed_zones == frozenset({"fan"})


def test_successful_zone_writes_logged_at_info(install, caplog):
    # -v (INFO) shows GPU color changes, as at HEAD and as CLAUDE.md promises.
    install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    with caplog.at_level(logging.INFO, logger="rgbctl.gpu"):
        caplog.clear()
        dev.apply({"top": RGB(1, 2, 3), "fan": RGB(4, 5, 6)}, "static", 5)
    zone = [(r.levelno, r.getMessage()) for r in caplog.records
            if r.getMessage().startswith("GPU zone")]
    assert zone == [(logging.INFO, "GPU zone top ch=6 rgb=(1,2,3) ok"),
                    (logging.INFO, "GPU zone fan ch=7 rgb=(4,5,6) ok")]


def test_init_read_failure_does_not_abort_detection(install, caplog):
    fake = install(rig())
    orig = fake.ADL2_Display_WriteAndReadI2C

    def no_reads(ctx, adapter, req_ref):
        rc = orig(ctx, adapter, req_ref)
        return -1 if req_ref._obj.iAction == READ else rc

    fake.ADL2_Display_WriteAndReadI2C = no_reads
    with caplog.at_level(logging.WARNING, logger="rgbctl.gpu"):
        assert len(gpu.ASRockGPUBackend().detect()) == 1
    assert len(fake.i2c) == 4
    assert sum("read failed" in r.getMessage() for r in caplog.records) == 2


# --------------------------------------------------------------------------- (f) lifetime


def test_allocator_keeps_blocks_alive_until_close(install):
    fake = install(rig())
    adl = ADL()
    assert adl.open()
    assert all(fake.blocks) and adl.live_allocations == 2
    assert fake.callback is adl._alloc.callback  # thunk referenced by the instance
    ctypes.memmove(fake.blocks[0], b"A" * 64, 64)
    ctypes.memmove(fake.blocks[1], b"Z", 1)  # size-0 request still got >= 1 byte
    gc.collect()
    assert ctypes.string_at(fake.blocks[0], 64) == b"A" * 64
    assert ctypes.string_at(fake.blocks[1], 1) == b"Z"

    adl.close()
    assert fake.destroyed == [0xADC0]
    assert adl.live_allocations == 0
    adl.close()
    assert fake.calls.count("Destroy") == 1


def test_failed_destroy_never_frees_blocks(install, monkeypatch):
    fake = install(rig())
    fake.ADL2_Main_Control_Destroy = lambda ctx: -1
    monkeypatch.setattr(adl_i2c, "_ORPHANED", [])
    adl = ADL()
    assert adl.open()
    alloc = adl._alloc
    adl.close()
    assert adl_i2c._ORPHANED == [alloc] and len(alloc) == 2


def test_device_close_keeps_context_backend_close_idempotent(install):
    fake = install(rig())
    backend = gpu.ASRockGPUBackend()
    (dev,) = backend.detect()
    dev.close()
    assert "Destroy" not in fake.calls
    backend.close()
    backend.close()
    assert fake.calls.count("Destroy") == 1


def test_init_exception_closes_context_before_propagating(install):
    fake = install(rig())
    fake.raise_on_i2c = True
    backend = gpu.ASRockGPUBackend()
    with pytest.raises(OSError, match="fake driver fault"):
        backend.detect()
    assert fake.calls.count("Destroy") == 1
    backend.close()  # registry also calls close()
    assert fake.calls.count("Destroy") == 1


# --------------------------------------------------------------------------- (g) pacing


def test_cross_apply_gap_never_below_20ms(install, clock):
    fake = install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    fake.i2c.clear()
    colors = {"top": RGB(1, 1, 1), "fan": RGB(2, 2, 2)}
    dev.apply(colors, "static", 5)
    clock.now += 0.005  # caller comes back after 5 ms
    dev.apply(colors, "static", 5)
    dev.apply({"fan": RGB(3, 3, 3)}, "static", 5)  # immediately
    times = [r["t"] for r in fake.i2c]
    assert len(times) == 5
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= 0.020 - 1e-9 for g in gaps), gaps
    assert clock.sleeps == pytest.approx([0.020, 0.015, 0.020, 0.020])


def test_no_wait_when_gap_already_elapsed(install, clock):
    install(rig())
    (dev,) = gpu.ASRockGPUBackend().detect()
    dev.apply({"top": RGB(1, 1, 1)}, "static", 5)
    clock.now += 1.0
    dev.apply({"top": RGB(1, 1, 1)}, "static", 5)
    assert clock.sleeps == []


# --------------------------------------------------------------------------- (h) diagnostic


def _load_diagnostic():
    path = Path(__file__).with_name("gpu_diagnostic.py")
    spec = importlib.util.spec_from_file_location("gpu_diagnostic_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_diagnostic_import_loads_no_dll(monkeypatch):
    loads = []
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: loads.append(a), raising=False)
    _load_diagnostic()
    assert loads == []


def test_diagnostic_identification_issues_no_i2c(install, capsys):
    fake = install(rig())
    diag = _load_diagnostic()
    asked = []
    assert diag.main([], input_fn=asked.append) == 0
    assert fake.i2c == [] and asked == []
    assert fake.calls.count("Destroy") == 1
    out = capsys.readouterr().out
    assert f"VERIFIED: primary adapter {RIG_PRIMARY} is a supported card" in out
    assert "(PCI 3:0.0)" in out
    assert "NOT VERIFIED" not in out
    assert diag.SUPPORTED_CARDS is gpu.SUPPORTED_CARDS


def test_diagnostic_identify_reports_igpu_not_supported(install, capsys):
    fake = install(rig(), primary=IGPU_INDEX)
    diag = _load_diagnostic()
    asked = []
    assert diag.main([], input_fn=asked.append) == 2
    assert diag.main(["--test", "colors"], input_fn=asked.append) == 2
    assert fake.i2c == [] and "I2C" not in fake.calls and asked == []
    out = capsys.readouterr().out
    lines = out.splitlines()
    # Every adapter is listed, each followed by why it is (not) supported.
    dgpu_why = "supported: 1002:7550 subsys 54031849"
    igpu_why = ("not supported: 1002:164E subsys 364E1849 is not in the "
                "supported set (same board-partner subvendor 0x1849")
    for index, _bus, _dev, _fn, pnp in RIG_TABLE:
        why = dgpu_why if index in DGPU_INDICES else igpu_why
        rows = [i for i, line in enumerate(lines) if line.endswith(pnp)]
        assert len(rows) == 2  # identify run twice; suffixes keep each index's row unique
        assert all(why in lines[i + 1] for i in rows)
    assert "NOT VERIFIED: supported card at 3:0.0 is not the primary" in out
    assert "Refusing active test" in out


def test_diagnostic_refuses_active_test_on_unverified_target(install, capsys):
    fake = install([FakeAdapter(0, 3, ASROCK_PNP), FakeAdapter(5, 12, OTHER_PNP)], primary=5)
    diag = _load_diagnostic()
    asked = []
    assert diag.main(["--test", "colors"], input_fn=asked.append) == 2
    assert fake.i2c == [] and asked == []
    assert "NOT VERIFIED" in capsys.readouterr().out


def test_diagnostic_requires_confirmation(install):
    fake = install(rig())
    diag = _load_diagnostic()
    assert diag.main(["--test", "init"], input_fn=lambda _: "y") == 1
    assert fake.i2c == []


def test_diagnostic_color_test_known_channels_only(install, monkeypatch):
    fake = install(rig())
    diag = _load_diagnostic()
    monkeypatch.setattr(diag, "time", FakeClock())
    assert diag.main(["--test", "colors"], input_fn=lambda _: "YES") == 0
    writes = [r["data"] for r in fake.i2c if r["action"] == WRITE]
    assert writes[:2] == [b"\x14\x00\x02", b"\x14\x00\x01"]
    assert [w[2] for w in writes[2:]] == [6, 7]
    assert all(len(w) == 12 for w in writes[2:])
    assert {(r["adapter"], r["line"], r["addr"]) for r in fake.i2c} == {(RIG_PRIMARY, 1, 0x6C)}


def test_diagnostic_explicit_channels(install, monkeypatch):
    fake = install(rig())
    diag = _load_diagnostic()
    monkeypatch.setattr(diag, "time", FakeClock())
    assert diag.main(["--test", "colors", "--channels", "3", "6"], input_fn=lambda _: "YES") == 0
    assert [r["data"][2] for r in fake.i2c if r.get("data") and len(r["data"]) == 12] == [3, 6]

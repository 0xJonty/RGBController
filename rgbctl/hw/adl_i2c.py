"""AMD Display Library (ADL) I2C wrapper — thin ctypes binding over atiadlxx.dll.

The ADL DLL ships with AMD Adrenalin. It exposes raw I2C on the GPU's display buses,
which is how RGB controllers on AMD cards are reached on Windows (OpenRGB uses the same
path). No admin required — the driver mediates access.

SECURITY: I2C goes only to a *verified target*. `open()` requires
ADL2_Adapter_Primary_Get to succeed. The primary index is not fixed (5 when the protocol
was validated, 7 after a restart); index 0 is the rig's iGPU, so there is no fallback
index. `select_target()` then correlates that primary index with the physical card it
belongs to and accepts it only when the card's exact PCI identity (VEN_, DEV_ and the
full 32-bit SUBSYS_ from its PNP string) is in the caller's supported set. A subvendor
alone is not an identity: the rig's Ryzen iGPU also carries ASRock's 0x1849. Until a
target is selected, `write()`/`read()` refuse without touching the DLL.
"""

from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import c_char, c_char_p, c_int, c_void_p
from dataclasses import dataclass
from typing import Collection, NamedTuple, Sequence

log = logging.getLogger("rgbctl.adl")

# ADL constants
ADL_MAX_PATH = 256
ADL_DL_I2C_ACTIONREAD = 0x01
ADL_DL_I2C_ACTIONWRITE = 0x02
# OEM line 1 is the only line that reaches the RGB controller (OEM2 returns rc=-1; OEM3
# is irrelevant — CLAUDE.md). It is the only line this module ever addresses.
ADL_DL_I2C_LINE_OEM = 0x00000001
I2C_SPEED_KHZ = 100

ADL_OK = 0
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800


class AdapterInfo(ctypes.Structure):
    # ADL SDK AdapterInfo (adl_structures.h), Windows layout. Order must match the SDK.
    _fields_ = [
        ("iSize", c_int),
        ("iAdapterIndex", c_int),
        ("strUDID", c_char * ADL_MAX_PATH),
        ("iBusNumber", c_int),
        ("iDeviceNumber", c_int),
        ("iFunctionNumber", c_int),
        ("iVendorID", c_int),
        ("strAdapterName", c_char * ADL_MAX_PATH),
        ("strDisplayName", c_char * ADL_MAX_PATH),
        ("iPresent", c_int),
        ("iExist", c_int),
        ("strDriverPath", c_char * ADL_MAX_PATH),
        ("strDriverPathExt", c_char * ADL_MAX_PATH),
        ("strPNPString", c_char * ADL_MAX_PATH),
        ("iOSDisplayIndex", c_int),
    ]


class ADLI2C(ctypes.Structure):
    _fields_ = [
        ("iSize", c_int),
        ("iLine", c_int),
        ("iAddress", c_int),
        ("iOffset", c_int),
        ("iAction", c_int),
        ("iSpeed", c_int),
        ("iDataSize", c_int),
        ("pcData", c_char_p),
    ]


# adl_sdk.h: typedef void* (__stdcall *ADL_MAIN_MALLOC_CALLBACK)(int). WINFUNCTYPE is
# __stdcall (identical to cdecl on x64); CFUNCTYPE keeps the module importable off Windows.
_ADL_MALLOC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(c_void_p, c_int)

# Allocators whose context was never confirmed destroyed. Native code may still hold
# their blocks or call their callback, so they are kept for the life of the process.
_ORPHANED: list[_ADLAllocator] = []


class _ADLAllocator:
    """Backing store for ADL_MAIN_MALLOC_CALLBACK, owned by one ADL context.

    Contract (ADL SDK, ADL2_Main_Control_Create): "ADL internally uses this callback to
    allocate memory for the output parameters returned to the user and user is
    responsible to free the memory once used ... ADL internal takes care of allocating
    and de allocating the memory for its local variables." The SDK sample pairs it with
    malloc/free. So ADL never frees these blocks and we cannot tell when native code is
    done with one: every block, and the callback thunk itself, stays referenced here
    until ADL2_Main_Control_Destroy has returned ADL_OK.
    """

    def __init__(self) -> None:
        self._buffers: list[ctypes.Array[c_char]] = []
        self._lock = threading.Lock()
        self.callback = _ADL_MALLOC(self._alloc)

    def _alloc(self, size: int) -> int | None:
        try:
            # malloc(0) may return a unique pointer; never hand ADL NULL for size <= 0.
            buf = ctypes.create_string_buffer(max(1, size))
        except Exception:
            return None  # NULL, like a failed malloc; never raise into native code
        with self._lock:
            self._buffers.append(buf)
        return ctypes.addressof(buf)

    def __len__(self) -> int:
        with self._lock:
            return len(self._buffers)

    def release(self) -> None:
        with self._lock:
            self._buffers.clear()


class PciIdentity(NamedTuple):
    """Exact PCI identity from a PNP hardware ID such as
    PCI\\VEN_1002&DEV_7550&SUBSYS_54031849. `subsystem` is the full 32-bit SUBSYS_ field:
    subdevice in the high 16 bits, subvendor (board partner) in the low 16."""

    vendor: int
    device: int
    subsystem: int

    def __str__(self) -> str:
        return f"{self.vendor:04X}:{self.device:04X} subsys {self.subsystem:08X}"


@dataclass(frozen=True)
class ADLAdapter:
    """One ADL adapter index. A physical card exposes several indices sharing its PCI
    location, so identity checks compare `location`, never `index`."""

    index: int
    bus: int
    device: int
    function: int
    exists: bool
    # From the PNP string; 0 when absent or malformed. iVendorID is not used: SDK samples
    # compare it to decimal 1002.
    vendor: int     # VEN_xxxx
    device_id: int  # DEV_xxxx
    subsystem: int  # SUBSYS_ssssvvvv, all 32 bits
    pnp: str

    @property
    def location(self) -> tuple[int, int, int]:
        return (self.bus, self.device, self.function)

    @property
    def subvendor(self) -> int:
        """Board partner (low 16 bits of SUBSYS_; ASRock = 0x1849). Display only: never
        an identity on its own."""
        return self.subsystem & 0xFFFF

    @property
    def identity(self) -> PciIdentity | None:
        """Exact identity, or None unless VEN_, DEV_ and SUBSYS_ all parsed."""
        if self.vendor and self.device_id and self.subsystem:
            return PciIdentity(self.vendor, self.device_id, self.subsystem)
        return None

    @property
    def malformed(self) -> bool:
        """A PNP string is present but does not yield a complete identity."""
        return bool(self.pnp) and self.identity is None


def _loc(location: tuple[int, int, int]) -> str:
    return "%d:%d.%d" % location


def correlate_primary(
    adapters: Sequence[ADLAdapter], primary: int, supported: Collection[PciIdentity]
) -> tuple[ADLAdapter | None, str]:
    """Return (primary entry, "") if the primary adapter's physical card has an identity
    in `supported`, else (None, reason). Pure: decides on enumeration data alone, no I/O.

    The card is every index at the primary's PCI location. Each of them that carries a
    PNP string must parse to a complete identity, and all of them must agree on exactly
    one; an index with an empty PNP string defers to its siblings.
    """
    supported = frozenset(supported)
    entry = next((a for a in adapters if a.index == primary), None)
    if entry is None:
        return None, f"primary adapter {primary} is not in the ADL enumeration"
    where = f"primary adapter {primary} at {_loc(entry.location)}"
    card = [a for a in adapters if a.location == entry.location]
    bad = [a for a in card if a.malformed]
    if bad:
        return None, (f"{where}: PNP string {bad[0].pnp!r} (adapter {bad[0].index}) is not a "
                      f"complete PCI\\VEN_&DEV_&SUBSYS_ identity")
    found = {a.identity for a in card if a.identity is not None}
    if not found:
        return None, f"{where} has no PNP identity"
    if len(found) > 1:
        return None, (f"{where} reports conflicting identities: "
                      f"{', '.join(sorted(map(str, found)))}")
    (ident,) = found
    if ident in supported:
        return entry, ""
    allowed = ", ".join(sorted(map(str, supported))) or "none"
    elsewhere = sorted({a.location for a in adapters
                        if a.identity in supported and a.location != entry.location})
    if elsewhere:
        return None, (f"supported card at {', '.join(map(_loc, elsewhere))} is not the "
                      f"primary display adapter ({where} is {ident}; supported: {allowed})")
    return None, f"{where} is {ident}, not a supported card (supported: {allowed})"


class ADL:
    """Loads ADL, enumerates AMD adapters, exposes raw I2C write/read to one verified
    target. Every DLL call is serialized on one lock: the SDK states ADL is not
    guaranteed thread-safe and the client must serialize ADL calls."""

    def __init__(self) -> None:
        self._lib = None
        self._ctx = c_void_p()
        self._alloc: _ADLAllocator | None = None
        self._primary: int | None = None
        self._target: int | None = None
        self._lock = threading.RLock()

    @property
    def primary(self) -> int | None:
        """Primary display adapter index from ADL2_Adapter_Primary_Get, or None."""
        return self._primary

    @property
    def target(self) -> int | None:
        """Adapter index I2C is issued to; None until `select_target()` verifies it."""
        return self._target

    @property
    def live_allocations(self) -> int:
        """Blocks handed to ADL that are still held for this context."""
        alloc = self._alloc
        return len(alloc) if alloc is not None else 0

    def open(self) -> bool:
        with self._lock:
            if self._lib is not None:
                return True
            try:
                lib = ctypes.WinDLL("atiadlxx.dll", winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
            except Exception as e:  # not Windows / Adrenalin not installed
                log.info("atiadlxx.dll not available: %s", e)
                return False
            self._lib, self._alloc = lib, _ADLAllocator()
            try:
                # ADL2 (context-based); the allocator outlives the context (see _ADLAllocator).
                rc = lib.ADL2_Main_Control_Create(self._alloc.callback, 1, ctypes.byref(self._ctx))
                if rc != ADL_OK:
                    log.warning("ADL2_Main_Control_Create failed: %d", rc)
                    self.close()
                    return False
                # ADL2_Display_WriteAndReadI2C must target the primary display adapter,
                # not an enumeration index (OpenRGB i2c_smbus_amdadl::i2c_xfer).
                # SECURITY: no fallback — index 0 is the rig's iGPU.
                primary = c_int(-1)
                rc = lib.ADL2_Adapter_Primary_Get(self._ctx, ctypes.byref(primary))
                if rc != ADL_OK or primary.value < 0:
                    log.warning("ADL2_Adapter_Primary_Get failed (rc=%d index=%d); "
                                "GPU I2C disabled", rc, primary.value)
                    self.close()
                    return False
            except BaseException:
                self.close()
                raise
            self._primary = primary.value
            log.info("ADL primary display adapter: %d", self._primary)
            return True

    def close(self) -> None:
        """Destroy the context exactly once (idempotent), then release its allocations."""
        with self._lock:
            lib, ctx, alloc = self._lib, self._ctx, self._alloc
            self._lib, self._ctx, self._alloc = None, c_void_p(), None
            self._primary = self._target = None
            if alloc is None:
                return  # never opened, or already closed
            destroyed = False
            if lib is not None and ctx:
                try:
                    destroyed = lib.ADL2_Main_Control_Destroy(ctx) == ADL_OK
                except Exception as e:
                    log.debug("ADL2_Main_Control_Destroy raised: %s", e)
            if destroyed:
                alloc.release()
            else:
                # Native code may still reference these blocks: leak them, never free.
                if ctx:
                    log.warning("ADL2_Main_Control_Destroy failed; keeping its memory alive")
                _ORPHANED.append(alloc)

    def adapters(self) -> list[ADLAdapter]:
        """Every AdapterInfo entry. No dedup: one card exposes several ADL indices and
        dropping any of them could hide the primary."""
        with self._lock:
            if self._lib is None:
                return []
            num = c_int(0)
            if self._lib.ADL2_Adapter_NumberOfAdapters_Get(self._ctx, ctypes.byref(num)) != ADL_OK:
                return []
            if num.value <= 0:
                return []
            arr = (AdapterInfo * num.value)()
            if self._lib.ADL2_Adapter_AdapterInfo_Get(self._ctx, arr, ctypes.sizeof(arr)) != ADL_OK:
                return []
        out: list[ADLAdapter] = []
        for a in arr:
            # SECURITY: ASCII with replacement, never errors="ignore". Dropping a byte
            # turns SUBSYS_5403\xff1849 into the supported 54031849, and a UTF-8 decode
            # lets str.upper() fold e.g. U+017F into 'S' (an 'SUBSYS' key that was never
            # sent). U+FFFD fails the exact-width hex check of VEN_/DEV_/SUBSYS_; in the
            # ignored instance path it is harmless.
            pnp = a.strPNPString.decode("ascii", errors="replace")
            out.append(ADLAdapter(
                index=a.iAdapterIndex, bus=a.iBusNumber, device=a.iDeviceNumber,
                function=a.iFunctionNumber, exists=bool(a.iExist),
                vendor=_parse_pnp_hex(pnp, "VEN_", 4),
                device_id=_parse_pnp_hex(pnp, "DEV_", 4),
                subsystem=_parse_pnp_hex(pnp, "SUBSYS_", 8), pnp=pnp,
            ))
        return out

    def select_target(self, supported: Collection[PciIdentity]) -> ADLAdapter | None:
        """Verify the primary adapter belongs to a card whose exact identity is in
        `supported` and enable I2C to it. Returns its entry, or None (I2C stays disabled)
        with the reason logged."""
        supported = frozenset(supported)
        with self._lock:
            self._target = None
            if self._lib is None or self._primary is None:
                return None
            adapters = self.adapters()
            entry, reason = correlate_primary(adapters, self._primary, supported)
            if entry is None:
                # A WARNING when something is present but unusable (a supported card that
                # is not primary, an unlisted primary, an unparseable primary card); a
                # machine without a supported card is the ordinary "no such device" case.
                primary = next((a for a in adapters if a.index == self._primary), None)
                present = any(a.identity in supported for a in adapters)
                garbled = primary is not None and any(
                    a.malformed for a in adapters if a.location == primary.location)
                level = (logging.WARNING if present or primary is None or garbled
                         else logging.INFO)
                log.log(level, "GPU I2C target refused: %s", reason)
                return None
            self._target = entry.index
            return entry

    def _xfer(self, action: int, addr8: int, buf: ctypes.Array[c_char], size: int) -> int | None:
        """One transaction on OEM line 1 of the verified target; None = refused, no DLL call."""
        with self._lock:
            if self._lib is None or self._target is None:
                log.warning("ADL I2C refused (addr=0x%02x): no verified target adapter", addr8)
                return None
            req = ADLI2C(
                iSize=ctypes.sizeof(ADLI2C),
                iLine=ADL_DL_I2C_LINE_OEM,
                iAddress=addr8,
                iOffset=0,
                iAction=action,
                iSpeed=I2C_SPEED_KHZ,
                iDataSize=size,
                pcData=ctypes.cast(buf, c_char_p),
            )
            return self._lib.ADL2_Display_WriteAndReadI2C(self._ctx, self._target, ctypes.byref(req))

    def write(self, addr8: int, data: bytes) -> bool:
        """Raw I2C write to 8-bit addr8 (no command prefix, no count byte — matches
        OpenRGB i2c_smbus_amdadl::i2c_xfer). Failures log at DEBUG: callers report."""
        buf = ctypes.create_string_buffer(bytes(data), max(1, len(data)))
        rc = self._xfer(ADL_DL_I2C_ACTIONWRITE, addr8, buf, len(data))
        if rc is None:
            return False
        if rc != ADL_OK:
            log.debug("ADL write(addr=0x%02x len=%d) rc=%d", addr8, len(data), rc)
        return rc == ADL_OK

    def read(self, addr8: int, length: int) -> bytes | None:
        """Raw I2C read of `length` bytes from 8-bit addr8; None on failure or refusal."""
        buf = ctypes.create_string_buffer(max(1, length))
        rc = self._xfer(ADL_DL_I2C_ACTIONREAD, addr8, buf, length)
        if rc is None:
            return None
        if rc != ADL_OK:
            log.debug("ADL read(addr=0x%02x len=%d) rc=%d", addr8, length, rc)
            return None
        return bytes(buf[:length])

    def probe(self, addr8: int) -> bool:
        """Read 1 byte to test device presence."""
        return self.read(addr8, 1) is not None


def _pnp_fields(pnp: str) -> dict[str, str]:
    """KEY -> value tokens of the hardware-ID segment of a PCI PNP string:
    'PCI\\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0\\6&31E3CDBB&0&00000009' ->
    {'VEN': '1002', 'DEV': '7550', 'SUBSYS': '54031849', 'REV': 'C0'}. The instance path
    after the second backslash is ignored. {} when not a PCI ID, a token has no key, or a
    key repeats (an ambiguous string proves nothing)."""
    parts = pnp.upper().split("\\")
    if len(parts) < 2 or parts[0] != "PCI":
        return {}
    fields: dict[str, str] = {}
    for token in parts[1].split("&"):
        key, sep, value = token.partition("_")
        if not sep or not key or key in fields:
            return {}
        fields[key] = value
    return fields


def _parse_pnp_hex(pnp: str, key: str, digits: int) -> int:
    """Hex field `key` ('VEN_', 'DEV_', 'SUBSYS_') of a PCI PNP string such as
    'PCI\\VEN_1002&DEV_7550&SUBSYS_54031849&REV_C0'; 0 when absent or malformed."""
    field = _pnp_fields(pnp).get(key.rstrip("_"), "")
    # Exact width only: int() would also accept a truncated field, '_' or a sign.
    if len(field) != digits or any(c not in "0123456789ABCDEF" for c in field):
        return 0
    return int(field, 16)

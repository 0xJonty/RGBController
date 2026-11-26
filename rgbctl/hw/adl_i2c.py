"""AMD Display Library (ADL) I2C wrapper — thin ctypes binding over atiadlxx.dll.

The ADL DLL ships with AMD Adrenalin (confirmed installed). It exposes raw I2C on the
GPU's display buses, which is how RGB controllers on AMD cards are reached on Windows
(OpenRGB uses the same path). No admin required — the driver mediates access.

SECURITY (plan §5): callers must validate device identity (ASRock subvendor 0x1849)
before issuing writes, and tolerate the known ADL bad-read behaviour by retrying then
skipping rather than looping.

NOTE: I2C line selection and the 7-bit→8-bit address convention are hardware-validated
on the target card; constants below follow OpenRGB's AMD ADL implementation. Marked
where a live check on the RX 9070 XT should confirm.
"""

from __future__ import annotations

import ctypes
import logging
from ctypes import POINTER, c_char, c_char_p, c_int, c_void_p

log = logging.getLogger("rgbctl.adl")

# ADL constants
ADL_MAX_PATH = 256
ADL_DL_I2C_ACTIONREAD = 0x01
ADL_DL_I2C_ACTIONWRITE = 0x02
ADL_DL_I2C_LINE_OEM  = 0x00000001  # OEM I2C line — RGB controllers live here
ADL_DL_I2C_LINE_OEM2 = 0x00000002
ADL_DL_I2C_LINE_OEM3 = 0x00000003

ADL_OK = 0
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800


class AdapterInfo(ctypes.Structure):
    # Trimmed ADLAdapterInfo: only fields we read. Layout must match the SDK order.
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


# ctypes-compatible malloc for ADL
_ADL_MALLOC = ctypes.CFUNCTYPE(c_void_p, c_int)


@_ADL_MALLOC
def _malloc(size):
    return ctypes.cast(ctypes.create_string_buffer(size), c_void_p).value


class ADLAdapter:
    def __init__(self, index: int, subvendor: int):
        self.index = index
        self.subvendor = subvendor


class ADL:
    """Loads ADL, enumerates AMD adapters, exposes raw I2C write/read."""

    def __init__(self):
        self._lib = None
        self._ctx = c_void_p()
        self._primary = 0

    def open(self) -> bool:
        try:
            self._lib = ctypes.WinDLL("atiadlxx.dll", winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        except Exception as e:
            log.info("atiadlxx.dll not available: %s", e)
            return False
        # ADL2 (context-based) — thread-safe, no global state.
        rc = self._lib.ADL2_Main_Control_Create(_malloc, 1, ctypes.byref(self._ctx))
        if rc != ADL_OK:
            log.warning("ADL2_Main_Control_Create failed: %d", rc)
            return False
        # Cache the primary display adapter index — ADL2_Display_WriteAndReadI2C
        # must target the primary display adapter, not the enumeration adapter index.
        # (matches OpenRGB i2c_smbus_amdadl::i2c_xfer behaviour)
        primary = c_int(-1)
        if self._lib.ADL2_Adapter_Primary_Get(self._ctx, ctypes.byref(primary)) == ADL_OK:
            self._primary = primary.value
            log.info("ADL primary display adapter: %d", self._primary)
        else:
            log.warning("ADL2_Adapter_Primary_Get failed; falling back to adapter 0")
            self._primary = 0
        return True

    def close(self) -> None:
        if self._lib and self._ctx:
            try:
                self._lib.ADL2_Main_Control_Destroy(self._ctx)
            except Exception:
                pass

    def adapters(self) -> list[ADLAdapter]:
        """Return AMD adapters with their parsed PCI subvendor id."""
        if not self._lib:
            return []
        num = c_int(0)
        if self._lib.ADL2_Adapter_NumberOfAdapters_Get(self._ctx, ctypes.byref(num)) != ADL_OK:
            return []
        if num.value <= 0:
            return []
        arr = (AdapterInfo * num.value)()
        size = ctypes.sizeof(arr)
        if self._lib.ADL2_Adapter_AdapterInfo_Get(self._ctx, arr, size) != ADL_OK:
            return []

        out: list[ADLAdapter] = []
        seen: set[int] = set()
        for a in arr:
            if not a.iExist or a.iBusNumber in seen:
                continue
            seen.add(a.iBusNumber)
            subvendor = _parse_subvendor(a.strPNPString)
            out.append(ADLAdapter(a.iAdapterIndex, subvendor))
        return out

    def write(self, addr8: int, data: bytes) -> bool:
        """Raw I2C write to 8-bit addr8 on the OEM line via primary display adapter.

        Matches OpenRGB i2c_smbus_amdadl::i2c_xfer: no command prefix, no count byte,
        target = primary display adapter (ADL2_Adapter_Primary_Get), not enum index.
        """
        buf = ctypes.create_string_buffer(bytes(data), max(1, len(data)))
        req = ADLI2C(
            iSize=ctypes.sizeof(ADLI2C),
            iLine=ADL_DL_I2C_LINE_OEM,
            iAddress=addr8,
            iOffset=0,
            iAction=ADL_DL_I2C_ACTIONWRITE,
            iSpeed=100,
            iDataSize=len(data),
            pcData=ctypes.cast(buf, c_char_p),
        )
        rc = self._lib.ADL2_Display_WriteAndReadI2C(self._ctx, self._primary, ctypes.byref(req))
        if rc != ADL_OK:
            log.warning("ADL write(addr=0x%02x len=%d) rc=%d", addr8, len(data), rc)
        return rc == ADL_OK

    def read(self, addr8: int, length: int) -> bytes | None:
        """Raw I2C read from 8-bit addr8 on the OEM line via primary display adapter."""
        buf = ctypes.create_string_buffer(length)
        req = ADLI2C(
            iSize=ctypes.sizeof(ADLI2C),
            iLine=ADL_DL_I2C_LINE_OEM,
            iAddress=addr8,
            iOffset=0,
            iAction=ADL_DL_I2C_ACTIONREAD,
            iSpeed=100,
            iDataSize=length,
            pcData=ctypes.cast(buf, c_char_p),
        )
        rc = self._lib.ADL2_Display_WriteAndReadI2C(self._ctx, self._primary, ctypes.byref(req))
        if rc != ADL_OK:
            log.warning("ADL read(addr=0x%02x len=%d) rc=%d", addr8, length, rc)
            return None
        return bytes(buf[:length])

    def probe(self, addr8: int) -> bool:
        """Read 1 byte to test device presence."""
        return self.read(addr8, 1) is not None


def _parse_subvendor(pnp: bytes) -> int:
    """Extract subvendor from a PNP string containing 'SUBSYS_ddddvvvv'.

    SUBSYS encodes subdevice(high16) + subvendor(low16). ASRock = 0x1849.
    """
    s = pnp.decode(errors="ignore").upper()
    i = s.find("SUBSYS_")
    if i < 0:
        return 0
    hexpart = s[i + 7:i + 15]
    try:
        subsys = int(hexpart, 16)
    except ValueError:
        return 0
    return subsys & 0xFFFF

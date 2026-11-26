"""ADLX I2C wrapper — AMD's newer GPU library (amdadlx64.dll). REJECTED, UNUSED.

Nothing imports this module; it is kept for reference only. On the RX 9070 XT,
IADLXI2C::IsSupported returns false on every OEM line for address 0x6C (ADLX I2C is
display-only), so it cannot reach the RGB controller. The shipped GPU path is ADL's
ADL2_Display_WriteAndReadI2C on the primary adapter, which does drive the LEDs — see
hw/adl_i2c.py and backends/asrock_gpu_adl.py.

vtable indices from ADLX SDK Include/ISystem.h and Include/II2C.h:
  IADLXSystem (singleton — no Acquire/Release at vtable start):
    [0]=HybridGraphicsType [1]=GetGPUs [2]=QueryInterface [3]=GetDisplaysServices
    [4]=GetDesktopsServices [5]=GetGPUsChangedHandling [6]=EnableLog
    [7]=Get3DSettingsServices [8]=GetGPUTuningServices
    [9]=GetPerformanceMonitoringServices [10]=TotalSystemRAM [11]=GetI2C

  IADLXGPUList (IADLXInterface[0-2] + IADLXList[3-10] + IADLXGPUList-typed[11-12]):
    [0]=Acquire [1]=Release [2]=QI [3]=Size [4]=Empty [5]=Begin [6]=End
    [7]=At(→IADLXInterface) [8]=Clear [9]=Remove_Back [10]=Add_Back
    [11]=At_GPUList(→IADLXGPU) [12]=Add_Back_GPUList

  IADLXGPU (IADLXInterface[0-2] + IADLXGPU methods[3-18]):
    [0]=Acquire [1]=Release [2]=QI [3]=VendorId [4]=ASICFamilyType [5]=Type
    [6]=IsExternal [7]=Name [8]=DriverPath [9]=PNPString [10]=HasDesktops
    [11]=TotalVRAM [12]=VRAMType [13]=BIOSInfo [14]=DeviceId [15]=RevisionId
    [16]=SubSystemId [17]=SubSystemVendorId [18]=UniqueId

  IADLXI2C (IADLXInterface[0-2] + IADLXI2C methods[3-7]):
    [0]=Acquire [1]=Release [2]=QI [3]=Version [4]=IsSupported
    [5]=Read [6]=RepeatedStartRead [7]=Write

IADLXI2C::Write(line, speed, address, offset, dataSize, data*)
  Maps to SignalRGB bus.WriteBlock(register, maxLen, packet):
    offset  = register (0)          sent as first byte on wire after address
    data    = packet bytes          NO count byte
  line = I2C_LINE_OEM (1), speed = 100 kHz, address = 8-bit (7-bit<<1)
"""

from __future__ import annotations

import ctypes
import logging
from ctypes import POINTER, CFUNCTYPE, byref, c_int, c_long, c_uint, c_uint64, c_void_p

log = logging.getLogger("rgbctl.adlx")

ADLX_OK = 0
I2C_LINE_OEM = 1  # ADLX_I2C_LINE::I2C_LINE_OEM


def _read_ptr(addr: int) -> int:
    """Read a pointer-sized value from memory address addr."""
    if not addr:
        return 0
    return ctypes.c_void_p.from_address(addr).value or 0


def _vtcall(obj: c_void_p, idx: int, restype, *argtypes):
    """Return callable for vtable method[idx] on a COM-like interface pointer.

    Does NOT call — returns the typed function pointer ready to invoke.
    Raises ValueError if obj is null or vtable entry is null.
    """
    obj_addr = obj.value
    if not obj_addr:
        raise ValueError(f"_vtcall: null object pointer at vtable[{idx}]")
    vtbl = _read_ptr(obj_addr)
    if not vtbl:
        raise ValueError(f"_vtcall: null vtable pointer at vtable[{idx}]")
    fn_addr = _read_ptr(vtbl + idx * ctypes.sizeof(c_void_p))
    if not fn_addr:
        raise ValueError(f"_vtcall: null function pointer at vtable[{idx}]")
    return CFUNCTYPE(restype, c_void_p, *argtypes)(fn_addr)


class ADLXI2C:
    """I2C write/read for one GPU via ADLX IADLXI2C."""

    def __init__(self, lib, system: c_void_p, i2c: c_void_p):
        self._lib = lib
        self._system = system
        self._i2c = i2c

    def is_supported(self, addr8: int) -> bool:
        """IADLXI2C::IsSupported(line, address, &isSupported) [vtable[4]] — scan all lines."""
        fn = _vtcall(self._i2c, 4, c_int, c_int, c_int, POINTER(c_int))
        for line in (1, 2, 3, 4):
            supported = c_int(0)
            rc = fn(self._i2c, line, addr8, ctypes.byref(supported))
            log.info("ADLX I2C IsSupported(line=%d, addr=0x%02x): rc=%d supported=%d",
                     line, addr8, rc, supported.value)
        # return result for configured line
        supported = c_int(0)
        rc = _vtcall(self._i2c, 4, c_int, c_int, c_int, POINTER(c_int))(
            self._i2c, I2C_LINE_OEM, addr8, ctypes.byref(supported))
        return rc == ADLX_OK and supported.value != 0

    def write(self, addr8: int, offset: int, data: bytes) -> bool:
        """IADLXI2C::Write(line, speed, address, offset, dataSize, data)."""
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        fn = _vtcall(self._i2c, 7, c_int, c_int, c_int, c_int, c_int, c_int, c_void_p)
        rc = fn(self._i2c, I2C_LINE_OEM, 100, addr8, offset, len(data),
                ctypes.cast(buf, c_void_p))
        if rc != ADLX_OK:
            log.warning("ADLX Write(addr=0x%02x offset=%d len=%d) rc=%d",
                        addr8, offset, len(data), rc)
        return rc == ADLX_OK

    def read(self, addr8: int, offset: int, length: int) -> bytes | None:
        """IADLXI2C::Read(line, speed, address, offset, dataSize, data)."""
        buf = ctypes.create_string_buffer(length)
        fn = _vtcall(self._i2c, 5, c_int, c_int, c_int, c_int, c_int, c_int, c_void_p)
        rc = fn(self._i2c, I2C_LINE_OEM, 100, addr8, offset, length,
                ctypes.cast(buf, c_void_p))
        if rc != ADLX_OK:
            log.warning("ADLX Read(addr=0x%02x offset=%d len=%d) rc=%d",
                        addr8, offset, length, rc)
            return None
        return bytes(buf[:length])

    def close(self) -> None:
        if self._i2c.value:
            try:
                _vtcall(self._i2c, 1, c_long)(self._i2c)
            except Exception:
                pass
            self._i2c = c_void_p(0)
        if self._lib:
            try:
                term = CFUNCTYPE(c_int)(self._lib.ADLXTerminate)
                term()
            except Exception:
                pass
            self._lib = None


def open_standalone() -> ADLXI2C | None:
    """Init ADLX standalone (no ADL context sharing); return I2C for ASRock GPU."""
    try:
        lib = ctypes.windll.LoadLibrary("amdadlx64")
    except Exception as e:
        log.info("amdadlx64.dll not available: %s", e)
        return None

    lib.ADLXQueryFullVersion.restype = c_uint64
    version = lib.ADLXQueryFullVersion()
    log.info("ADLX version: 0x%016x", version)

    # ADLXInitialize(version, &system) — standalone, no ADL context needed
    system = c_void_p(0)
    ADLXInit_t = CFUNCTYPE(c_int, c_uint64, POINTER(c_void_p))
    init_fn = ADLXInit_t(lib.ADLXInitialize)
    rc = init_fn(version, byref(system))
    if rc != ADLX_OK or not system.value:
        log.warning("ADLXInitialize failed: rc=%d", rc)
        return None
    log.info("ADLX initialized, system=0x%x", system.value)

    # system->GetGPUs(&gpuList)  [vtable[1]]
    gpu_list = c_void_p(0)
    rc = _vtcall(system, 1, c_int, POINTER(c_void_p))(system, byref(gpu_list))
    if rc != ADLX_OK or not gpu_list.value:
        log.warning("ADLX GetGPUs failed: rc=%d", rc)
        return None

    # gpuList->Size()  [vtable[3]]
    count = _vtcall(gpu_list, 3, c_uint)(gpu_list)
    log.info("ADLX GPU count: %d", count)

    asrock_gpu = c_void_p(0)
    for i in range(count):
        gpu = c_void_p(0)
        # gpuList->At_GPUList(i, &gpu)  [vtable[11]]
        rc = _vtcall(gpu_list, 11, c_int, c_uint, POINTER(c_void_p))(
            gpu_list, i, byref(gpu))
        if rc != ADLX_OK or not gpu.value:
            continue
        # gpu->SubSystemVendorId(&str)  [vtable[17]]
        sv_str = ctypes.c_char_p(0)
        rc2 = _vtcall(gpu, 17, c_int, POINTER(ctypes.c_char_p))(gpu, byref(sv_str))
        if rc2 == ADLX_OK and sv_str.value:
            sv = sv_str.value.decode(errors="ignore").lower()
            log.info("ADLX GPU[%d] subvendor=%s", i, sv)
            if "1849" in sv:
                asrock_gpu = gpu
                break
        if gpu.value != asrock_gpu.value:
            _vtcall(gpu, 1, c_long)(gpu)

    _vtcall(gpu_list, 1, c_long)(gpu_list)

    if not asrock_gpu.value:
        log.info("ADLX: no ASRock GPU (subvendor 1849) found")
        return None

    # system->GetI2C(gpu, &i2c)  [vtable[11]]
    i2c = c_void_p(0)
    rc = _vtcall(system, 11, c_int, c_void_p, POINTER(c_void_p))(
        system, asrock_gpu, byref(i2c))
    _vtcall(asrock_gpu, 1, c_long)(asrock_gpu)

    if rc != ADLX_OK or not i2c.value:
        log.warning("ADLX GetI2C failed: rc=%d", rc)
        return None

    log.info("ADLX I2C obtained: 0x%x", i2c.value)
    obj = ADLXI2C(lib, system, i2c)
    obj.is_supported(0x6C)  # log whether OEM line + ASRock addr is accessible
    return obj

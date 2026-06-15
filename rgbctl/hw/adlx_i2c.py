"""ADLX I2C wrapper — AMD's newer GPU library (amdadlx64.dll).

SignalRGB uses ADLX for AMD GPU I2C rather than the older atiadlxx ADL.
ADLX's IADLXI2C::Write does a clean I2C write without ADL's silent-noop behavior
on newer RDNA GPUs.

vtable indices from ADLX SDK Include/ISystem.h and Include/II2C.h:
  IADLXSystem (no Acquire/Release — singleton):
    [0]=HybridGraphicsType [1]=GetGPUs [2]=QueryInterface [3]=GetDisplaysServices
    [4]=GetDesktopsServices [5]=GetGPUsChangedHandling [6]=EnableLog
    [7]=Get3DSettingsServices [8]=GetGPUTuningServices
    [9]=GetPerformanceMonitoringServices [10]=TotalSystemRAM [11]=GetI2C

  IADLXGPUList (IADLXInterface base + IADLXList + IADLXGPUList):
    [0]=Acquire [1]=Release [2]=QI [3]=Size [4]=Empty [5]=Begin [6]=End
    [7]=At(→IADLXInterface) [8]=Clear [9]=Remove_Back [10]=Add_Back
    [11]=At_GPUList(→IADLXGPU) [12]=Add_Back_GPUList

  IADLXGPU (IADLXInterface + IADLXGPU methods):
    [0]=Acquire [1]=Release [2]=QI [3]=VendorId [4]=ASICFamilyType [5]=Type
    [6]=IsExternal [7]=Name [8]=DriverPath [9]=PNPString [10]=HasDesktops
    [11]=TotalVRAM [12]=VRAMType [13]=BIOSInfo [14]=DeviceId [15]=RevisionId
    [16]=SubSystemId [17]=SubSystemVendorId [18]=UniqueId

  IADLXI2C (IADLXInterface + IADLXI2C methods):
    [0]=Acquire [1]=Release [2]=QI [3]=Version [4]=IsSupported
    [5]=Read [6]=RepeatedStartRead [7]=Write

IADLXI2C::Write(line, speed, address, offset, dataSize, data*)
  line    = I2C_LINE_OEM (1)  — OEM I2C bus on GPU
  speed   = 100               — kHz
  address = 8-bit address     — 7-bit addr << 1
  offset  = register byte     — sent as first byte on wire after address
  dataSize = len(data)
  data    = payload bytes

Wire: [addr_W] [offset] [data[0]] ... [data[N-1]]
"""

from __future__ import annotations

import ctypes
import logging
from ctypes import POINTER, CFUNCTYPE, byref, c_int, c_long, c_uint, c_uint64, c_void_p

log = logging.getLogger("rgbctl.adlx")

ADLX_OK = 0
I2C_LINE_OEM = 1  # ADLX_I2C_LINE::I2C_LINE_OEM


def _read_ptr(addr: int) -> int:
    return ctypes.c_void_p.from_address(addr).value or 0


def _vtcall(obj: c_void_p, idx: int, restype, *argtypes):
    """Return callable for vtable method[idx] on a COM-like interface pointer."""
    obj_addr = obj.value
    vtbl = _read_ptr(obj_addr)
    fn_addr = _read_ptr(vtbl + idx * ctypes.sizeof(c_void_p))
    return CFUNCTYPE(restype, c_void_p, *argtypes)(fn_addr)


class ADLXI2C:
    """I2C write/read for one GPU via ADLX IADLXI2C."""

    def __init__(self, system: c_void_p, i2c: c_void_p):
        self._system = system
        self._i2c = i2c

    def write(self, addr8: int, offset: int, data: bytes) -> bool:
        """IADLXI2C::Write(line, speed, address, offset, dataSize, data)."""
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        fn = _vtcall(self._i2c, 7, c_int, c_int, c_int, c_int, c_int, c_int, c_void_p)
        rc = fn(self._i2c, I2C_LINE_OEM, 100, addr8, offset, len(data),
                ctypes.cast(buf, c_void_p))
        return rc == ADLX_OK

    def read(self, addr8: int, offset: int, length: int) -> bytes | None:
        """IADLXI2C::Read(line, speed, address, offset, dataSize, data)."""
        buf = ctypes.create_string_buffer(length)
        fn = _vtcall(self._i2c, 5, c_int, c_int, c_int, c_int, c_int, c_int, c_void_p)
        rc = fn(self._i2c, I2C_LINE_OEM, 100, addr8, offset, length,
                ctypes.cast(buf, c_void_p))
        if rc != ADLX_OK:
            return None
        return bytes(buf[:length])

    def close(self) -> None:
        if self._i2c.value:
            _vtcall(self._i2c, 1, c_long)(self._i2c)
            self._i2c = c_void_p(0)


def open_with_adl_ctx(adl_ctx: c_void_p) -> ADLXI2C | None:
    """Init ADLX using an existing ADL context; return I2C interface for the ASRock GPU."""
    try:
        lib = ctypes.windll.LoadLibrary("amdadlx64")
    except Exception as e:
        log.info("amdadlx64.dll not available: %s", e)
        return None

    version = lib.ADLXQueryFullVersion()
    lib.ADLXQueryFullVersion.restype = c_uint64
    version = lib.ADLXQueryFullVersion()

    # ADLXInitializeWithCallerAdl(version, &system, adlCtx, adlMemFree)
    FREE_T = CFUNCTYPE(None, POINTER(c_void_p))

    @FREE_T
    def _noop_free(pp: POINTER(c_void_p)) -> None:  # noqa: ARG001
        pass

    system = c_void_p(0)
    ADLXInitWithAdl_t = CFUNCTYPE(c_int, c_uint64, POINTER(c_void_p), c_void_p, c_void_p)
    init_fn = ADLXInitWithAdl_t(lib.ADLXInitializeWithCallerAdl)
    rc = init_fn(version, byref(system), adl_ctx, ctypes.cast(_noop_free, c_void_p))
    if rc != ADLX_OK or not system.value:
        log.warning("ADLXInitializeWithCallerAdl failed: rc=%d", rc)
        return None
    log.info("ADLX initialized, system=0x%x", system.value)

    # system->GetGPUs(&gpuList)  [vtable[1]]
    gpu_list = c_void_p(0)
    rc = _vtcall(system, 1, c_int, POINTER(c_void_p))(system, byref(gpu_list))
    if rc != ADLX_OK or not gpu_list.value:
        log.warning("ADLX GetGPUs failed: rc=%d", rc)
        return None

    # Count: gpuList->Size()  [vtable[3]]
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
            sv = sv_str.value.decode(errors="ignore").lower().strip()
            log.info("ADLX GPU[%d] subvendor=%s", i, sv)
            if "1849" in sv:
                asrock_gpu = gpu
                break
        # Release GPU if not the one we want
        if gpu.value != asrock_gpu.value:
            _vtcall(gpu, 1, c_long)(gpu)

    # Release gpu_list
    _vtcall(gpu_list, 1, c_long)(gpu_list)

    if not asrock_gpu.value:
        log.info("ADLX: no ASRock GPU (subvendor 1849) found")
        return None

    # system->GetI2C(gpu, &i2c)  [vtable[11]]
    i2c = c_void_p(0)
    rc = _vtcall(system, 11, c_int, c_void_p, POINTER(c_void_p))(
        system, asrock_gpu, byref(i2c))
    _vtcall(asrock_gpu, 1, c_long)(asrock_gpu)  # release GPU ref

    if rc != ADLX_OK or not i2c.value:
        log.warning("ADLX GetI2C failed: rc=%d", rc)
        return None

    log.info("ADLX I2C interface obtained: 0x%x", i2c.value)
    return ADLXI2C(system, i2c)

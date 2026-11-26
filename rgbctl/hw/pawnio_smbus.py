"""PawnIO SMBus transport — the single trust boundary to the kernel (SECURITY §1, §2).

PawnIO is a signed, scriptable kernel driver. We load ONE module (SmbusPIIX4.bin, AMD
FCH) and issue SMBus transactions through it. Everything dangerous about this project
lives in this file, so the safety controls live here too:

  SECURITY §1  Module authenticity: the .bin is hashed (SHA-256) and compared to a
               pinned value before `pawnio_load`. Fail closed if missing/mismatched.
  SECURITY §2  WRITE ALLOWLIST (brick prevention): DDR5 SPD EEPROM sits at 0x50-0x57 on
               the same bus; a stray write there can permanently corrupt RAM. Every
               write is rejected unless the target address is an RGB controller
               (0x70-0x77). No caller can bypass this — `_xfer`, the one routine that
               reaches the driver, re-checks the raw address itself before masking or
               driver access, so even an internal caller cannot skip the guard.

PawnIO C ABI (from PawnIOLib):
  pawnio_open(PHANDLE) / pawnio_load(HANDLE, blob, size) /
  pawnio_execute(HANDLE, name, in[], in_n, out[], out_n, *ret_n) / pawnio_close(HANDLE)
SMBus module exports `ioctl_smbus_xfer` with in = [addr, read_write, command, txn, data].
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("rgbctl.pawnio")

# --- SMBus protocol constants (must match the PawnIO module) ---
I2C_SMBUS_READ = 1
I2C_SMBUS_WRITE = 0
I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_WORD_DATA = 3

# --- SECURITY §2: the ONLY addresses this process may write to ---
RGB_WRITE_ALLOWLIST = frozenset(range(0x70, 0x78))  # ENE DDR5 RGB controllers
SPD_RANGE = frozenset(range(0x50, 0x58))            # DDR5 SPD — never write here

# ctypes aliases
UINT64 = ctypes.c_uint64
SIZE_T = ctypes.c_size_t
HANDLE = ctypes.c_void_p
PHANDLE = ctypes.POINTER(ctypes.c_void_p)
HRESULT = ctypes.c_long

# PawnIO installs to a dedicated directory not added to PATH by default.
_PAWNIO_DLL_CANDIDATES = [
    r"C:\Program Files\PawnIO\PawnIOLib.dll",
    r"C:\Program Files (x86)\PawnIO\PawnIOLib.dll",
    "PawnIOLib.dll",                                     # System32
]
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800


class WriteNotAllowed(Exception):
    """Raised when a write targets an address outside the RGB allowlist."""


def _is_int(v: object) -> bool:
    # bool is an int subclass; True/False are never meaningful addresses or directions.
    return isinstance(v, int) and not isinstance(v, bool)


class PawnIOSMBus:
    def __init__(self, module_path: Path):
        self.module_path = Path(module_path)
        self._dll = None
        self._handle = HANDLE()

    # --- lifecycle ---

    def open(self) -> bool:
        for candidate in _PAWNIO_DLL_CANDIDATES:
            try:
                self._dll = ctypes.WinDLL(candidate, winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
                log.info("Loaded PawnIOLib from: %s", candidate)
                break
            except Exception:
                continue
        if self._dll is None:
            log.info("PawnIOLib not found (is PawnIO installed?). Searched: %s",
                     ", ".join(_PAWNIO_DLL_CANDIDATES))
            return False
        self._setup_argtypes()

        blob = self._load_verified_module()
        if blob is None:
            return False

        try:
            rc = self._dll.pawnio_open(ctypes.byref(self._handle))
        except BaseException:
            self._handle = HANDLE()  # never trust an out-param from a failed open
            raise
        if rc != 0:
            log.warning("pawnio_open failed")
            self._handle = HANDLE()  # never trust an out-param from a failed open
            return False
        # The handle is live from here on: any failure (non-zero status, a ctypes SEH
        # OSError from the driver, MemoryError, KeyboardInterrupt) releases it before
        # returning, because no caller owns this bus until open() returns True.
        try:
            hr = self._dll.pawnio_load(
                self._handle, ctypes.create_string_buffer(blob), len(blob))
            if hr != 0:
                log.warning("pawnio_load(SmbusPIIX4) failed: 0x%08X", hr & 0xFFFFFFFF)
                self.close()
                return False
        except BaseException:
            self.close()  # idempotent
            raise
        return True

    def close(self) -> None:
        # Idempotent: the handle is cleared before the call so a second close (backend
        # shutdown after a partial detect, or open() failure cleanup) is a no-op.
        handle, self._handle = self._handle, HANDLE()
        if self._dll is not None and handle:
            try:
                self._dll.pawnio_close(handle)
            except Exception as e:
                log.debug("pawnio_close failed: %s", e)

    # --- SECURITY §1: verified module load (fail closed) ---

    def _load_verified_module(self) -> bytes | None:
        if not self.module_path.exists():
            log.error("SMBus module missing: %s", self.module_path)
            return None
        sha_file = self.module_path.with_suffix(self.module_path.suffix + ".sha256")
        if not sha_file.exists():
            log.error("Refusing to load %s: no pinned hash (%s). Populate it from the "
                      "official PawnIO.Modules release.", self.module_path.name, sha_file.name)
            return None
        fields = sha_file.read_text().split()
        expected = fields[0].strip().lower() if fields else ""
        if not expected:
            log.error("Refusing to load %s: pinned hash file %s is empty.",
                      self.module_path.name, sha_file.name)
            return None
        blob = self.module_path.read_bytes()
        actual = hashlib.sha256(blob).hexdigest()
        if actual != expected:
            log.error("SMBus module hash mismatch! expected %s got %s — refusing to load.",
                      expected, actual)
            return None
        return blob

    def _setup_argtypes(self) -> None:
        d = self._dll
        d.pawnio_open.argtypes = [PHANDLE]
        d.pawnio_open.restype = HRESULT
        d.pawnio_load.argtypes = [HANDLE, ctypes.c_char_p, SIZE_T]
        d.pawnio_load.restype = HRESULT
        d.pawnio_execute.argtypes = [
            HANDLE, ctypes.c_char_p, ctypes.POINTER(UINT64), SIZE_T,
            ctypes.POINTER(UINT64), SIZE_T, ctypes.POINTER(SIZE_T)]
        d.pawnio_execute.restype = HRESULT
        d.pawnio_close.argtypes = [HANDLE]
        d.pawnio_close.restype = HRESULT

    # --- transactions ---

    def _xfer(self, addr: int, read_write: int, command: int, txn: int, data: int = 0) -> int:
        # SECURITY §2 — validate the RAW address before any masking or driver access.
        # Only an exact I2C_SMBUS_READ counts as a read; anything else (including an
        # unknown read_write value) is treated as a write and must pass the allowlist.
        is_read = _is_int(read_write) and read_write == I2C_SMBUS_READ
        if not is_read:
            self._guard_write(addr)
            if not (_is_int(read_write) and read_write == I2C_SMBUS_WRITE):
                # Allowed address, but an unknown direction has no defined driver meaning.
                raise ValueError(f"Unknown SMBus read_write value {read_write!r}")
        if not _is_int(addr) or not 0 <= addr <= 0x7F:
            # A masked 0x150 would alias to 0x50 (SPD), so out-of-range never reaches the
            # driver, even for reads.
            raise ValueError(f"Invalid 7-bit SMBus address {addr!r}")
        if self._dll is None or not self._handle:
            raise OSError("PawnIO SMBus is not open")
        inputs = [addr, read_write, command & 0xFF, txn, data & 0xFFFF]
        in_buf = (UINT64 * len(inputs))(*inputs)
        out_buf = (UINT64 * 1)()
        ret_n = SIZE_T(0)
        hr = self._dll.pawnio_execute(
            self._handle, b"ioctl_smbus_xfer", in_buf, len(inputs),
            out_buf, 1, ctypes.byref(ret_n))
        if hr != 0:
            raise OSError(f"ioctl_smbus_xfer failed: 0x{hr & 0xFFFFFFFF:08X}")
        return out_buf[0] if ret_n.value else 0

    def _guard_write(self, addr: int) -> None:
        # SECURITY §2 — the chokepoint. Any write outside the RGB allowlist is fatal.
        # The int check matters: 0x70.0 hashes equal to 0x70 and would pass `in`.
        if not _is_int(addr) or addr not in RGB_WRITE_ALLOWLIST:
            if not _is_int(addr):
                target, where = repr(addr), "non-integer address"
            else:
                target = f"0x{addr:02X}"
                where = "SPD EEPROM" if addr in SPD_RANGE else "non-RGB address"
            raise WriteNotAllowed(
                f"Blocked SMBus write to {target} ({where}). Writes are restricted "
                f"to RGB controllers 0x70-0x77 to prevent hardware corruption.")

    # public, allowlist-guarded
    def write_byte_data(self, addr: int, cmd: int, value: int) -> None:
        self._guard_write(addr)
        self._xfer(addr, I2C_SMBUS_WRITE, cmd, I2C_SMBUS_BYTE_DATA, value)

    def write_word_data(self, addr: int, cmd: int, value: int) -> None:
        self._guard_write(addr)
        self._xfer(addr, I2C_SMBUS_WRITE, cmd, I2C_SMBUS_WORD_DATA, value)

    # reads are not allowlisted (detection probes 0x70-0x77 only in practice), but
    # `_xfer` still rejects anything that is not a valid 7-bit address
    def read_byte_data(self, addr: int, cmd: int) -> int:
        return self._xfer(addr, I2C_SMBUS_READ, cmd, I2C_SMBUS_BYTE_DATA)


def default_module_path() -> Path:
    """modules/SmbusPIIX4.bin next to the app (or its PyInstaller _internal)."""
    if not getattr(sys, "frozen", False) and (base := os.environ.get("RGBCTL_MODULE_DIR")):
        return Path(base) / "SmbusPIIX4.bin"
    return Path(__file__).resolve().parents[2] / "modules" / "SmbusPIIX4.bin"

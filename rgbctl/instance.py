"""Windows session-scoped single instance and show-window signal."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

_NAME = r"Local\RGBController"
_ALREADY_EXISTS = 183
_SYNCHRONIZE = 0x00100000
_EVENT_MODIFY_STATE = 0x0002
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("descriptor", wintypes.LPVOID),
        ("inherit", wintypes.BOOL),
    ]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.GetCurrentProcess.argtypes = ()
_kernel.GetCurrentProcess.restype = wintypes.HANDLE
_kernel.CreateMutexExW.argtypes = (
    ctypes.POINTER(_SecurityAttributes), wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
)
_kernel.CreateMutexExW.restype = wintypes.HANDLE
_kernel.CreateEventExW.argtypes = _kernel.CreateMutexExW.argtypes
_kernel.CreateEventExW.restype = wintypes.HANDLE
_kernel.SetEvent.argtypes = (wintypes.HANDLE,)
_kernel.SetEvent.restype = wintypes.BOOL
_kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
_kernel.WaitForSingleObject.restype = wintypes.DWORD
_kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel.CloseHandle.restype = wintypes.BOOL
_kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
_kernel.LocalFree.restype = wintypes.HLOCAL

_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_advapi.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
_advapi.OpenProcessToken.restype = wintypes.BOOL
_advapi.GetTokenInformation.argtypes = (
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
)
_advapi.GetTokenInformation.restype = wintypes.BOOL
_advapi.ConvertSidToStringSidW.argtypes = (wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR))
_advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
_convert_descriptor = _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
_convert_descriptor.argtypes = (
    wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID,
)
_convert_descriptor.restype = wintypes.BOOL


def _current_user_sid() -> str:
    token = wintypes.HANDLE()
    if not _advapi.OpenProcessToken(_kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        _advapi.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not _advapi.GetTokenInformation(token, _TOKEN_USER, buffer, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        user = _SidAndAttributes.from_buffer(buffer)
        sid = wintypes.LPWSTR()
        if not _advapi.ConvertSidToStringSidW(user.sid, ctypes.byref(sid)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return sid.value
        finally:
            _kernel.LocalFree(sid)
    finally:
        _kernel.CloseHandle(token)


def _security_descriptor():
    descriptor = wintypes.LPVOID()
    # Elevated tokens can omit the user's SID from their default DACL. Grant
    # that account access explicitly and allow medium-integrity launches.
    # The event carries no data or commands.
    user = _current_user_sid()
    sddl = f"D:(A;;GA;;;SY)(A;;GA;;;{user})S:(ML;;NW;;;ME)"
    if not _convert_descriptor(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return descriptor


class WindowsInstance:
    def __enter__(self) -> WindowsInstance:
        descriptor = _security_descriptor()
        self._show = None
        try:
            attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
            self._show = _kernel.CreateEventExW(
                ctypes.byref(attributes), _NAME + ".Show", 0, _SYNCHRONIZE | _EVENT_MODIFY_STATE,
            )
            if not self._show:
                raise ctypes.WinError(ctypes.get_last_error())
            ctypes.set_last_error(0)
            self._mutex = _kernel.CreateMutexExW(
                ctypes.byref(attributes), _NAME + ".Instance", 0, _SYNCHRONIZE,
            )
            error = ctypes.get_last_error()
            if not self._mutex:
                raise ctypes.WinError(error)
            self.primary = error != _ALREADY_EXISTS
        except OSError:
            if self._show:
                _kernel.CloseHandle(self._show)
            raise
        finally:
            _kernel.LocalFree(descriptor)
        return self

    def __exit__(self, *_exc) -> None:
        _kernel.CloseHandle(self._show)
        _kernel.CloseHandle(self._mutex)

    def request_show(self) -> None:
        if not _kernel.SetEvent(self._show):
            raise ctypes.WinError(ctypes.get_last_error())

    def take_show_request(self) -> bool:
        result = _kernel.WaitForSingleObject(self._show, 0)
        if result in (_WAIT_OBJECT_0, _WAIT_TIMEOUT):
            return result == _WAIT_OBJECT_0
        raise ctypes.WinError(ctypes.get_last_error())

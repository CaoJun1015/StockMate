"""Same Windows user, all interactive sessions. Keep handle until process exit."""
import ctypes as c
from ctypes import wintypes as w


class InstanceBusy(RuntimeError):
    pass


def api(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def acquire():
    kernel = c.WinDLL("kernel32", use_last_error=True)
    security = c.WinDLL("advapi32", use_last_error=True)
    token_info = api(security, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
    length = w.DWORD()
    token_info(-4, 1, None, 0, c.byref(length))  # GetCurrentProcessToken pseudo handle
    if not length.value:
        raise c.WinError(c.get_last_error())
    buffer = c.create_string_buffer(length.value)
    if not token_info(-4, 1, buffer, len(buffer), c.byref(length)):
        raise c.WinError(c.get_last_error())
    convert = api(security, "ConvertSidToStringSidW", w.BOOL, c.c_void_p, c.POINTER(w.LPWSTR))
    sid = w.LPWSTR()
    if not convert(c.c_void_p.from_buffer(buffer), c.byref(sid)):
        raise c.WinError(c.get_last_error())
    try:
        name = "Global\\StockMate." + sid.value
    finally:
        api(kernel, "LocalFree", c.c_void_p, c.c_void_p)(sid)
    create = api(kernel, "CreateMutexW", w.HANDLE, c.c_void_p, w.BOOL, w.LPCWSTR)
    c.set_last_error(0)
    handle = create(None, False, name)
    error = c.get_last_error()
    if not handle:
        raise c.WinError(error)
    close = api(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    if error == 183:
        close(handle)
        raise InstanceBusy("同一 Windows 用户已有 StockMate 实例，请返回已有窗口。")
    return lambda: close(handle)

"""当前进程的 Windows 完整性级别（RID）读取。

只读自己的进程令牌，不改任何权限、不碰别的进程、不枚举全机。
返回 int（如 8192 = Medium, 4096 = Low）；非 Windows 或任何 API 失败返回 None。
调用方必须把 None 当「未知」——不得当成正常。
"""

from __future__ import annotations

import sys
from typing import Optional

_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25  # TOKEN_INFORMATION_CLASS.TokenIntegrityLevel
_ERROR_INSUFFICIENT_BUFFER = 122


def _read_rid() -> Optional[int]:
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:  # noqa: BLE001 - 没有 ctypes 就当读不到
        return None

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TokenMandatoryLabel(ctypes.Structure):
        _fields_ = [("Label", _SidAndAttributes)]

    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        need = wintypes.DWORD(0)
        # 第一次只问大小：失败且是「缓冲区不足」才算正常
        if advapi.GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(need)):
            return None
        if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or need.value < ctypes.sizeof(_TokenMandatoryLabel):
            return None
        buf = ctypes.create_string_buffer(need.value)  # 动态大小，不用固定 2048
        got = wintypes.DWORD(0)
        if not advapi.GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, buf, need.value, ctypes.byref(got)):
            return None
        label = ctypes.cast(buf, ctypes.POINTER(_TokenMandatoryLabel)).contents
        sid = label.Label.Sid
        if not sid:
            return None
        count = advapi.GetSidSubAuthorityCount(sid)
        if not count:
            return None
        sub_count = int(count.contents.value)
        if sub_count <= 0:
            return None
        rid = advapi.GetSidSubAuthority(sid, sub_count - 1)
        if not rid:
            return None
        return int(rid.contents.value)
    finally:
        kernel.CloseHandle(token)


def current_integrity_rid() -> Optional[int]:
    """当前进程的完整性 RID；读不到就 None（不抛异常）。"""
    try:
        return _read_rid()
    except Exception:  # noqa: BLE001 - 任何意外都退化成「未知」
        return None


if __name__ == "__main__":
    _rid = current_integrity_rid()
    print("unknown" if _rid is None else _rid)

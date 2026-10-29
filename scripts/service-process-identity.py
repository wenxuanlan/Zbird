"""Read-only Windows process identity for zhuniao-stop.ps1.

Only stdlib ctypes: no app import, no config, no writes, no stop.
Prints one JSON object {pid, exe, creation} on success; any error exits
non-zero with no output, so callers only see the verified identity.
"""
import ctypes
from ctypes import wintypes
import json
import re
import sys

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _identity(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL

    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        raise OSError("open")
    try:
        size = wintypes.DWORD(32768)
        image = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
            raise OSError("image")
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(
            handle, *(ctypes.byref(t) for t in (created, exited, kernel_time, user_time))
        ):
            raise OSError("times")
    finally:
        kernel.CloseHandle(handle)
    creation = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return image.value, str(creation)


def main():
    if len(sys.argv) != 2 or not re.fullmatch(r"[1-9][0-9]*", sys.argv[1]):
        return 2
    pid = int(sys.argv[1])
    if pid > 0xFFFFFFFF:
        return 2
    exe, creation = _identity(pid)
    json.dump({"pid": pid, "exe": exe, "creation": creation}, sys.stdout)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        sys.exit(3)

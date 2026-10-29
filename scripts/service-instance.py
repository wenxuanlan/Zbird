"""Launch this project's service and record this exact Windows process, not a port owner.

The local receipt is not authenticated against an attacker able to write this root.
Old/manual launches without a receipt are deliberately not adopted.
"""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import runpy
import sys
import uuid


def main():
    root = Path(__file__).resolve().parent.parent
    os.environ["ZB_ROOT"] = str(root)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    handle = kernel.GetCurrentProcess()
    created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, kernel_time, user_time))):
        raise ctypes.WinError(ctypes.get_last_error())
    size = wintypes.DWORD(32768)
    image = ctypes.create_unicode_buffer(size.value)
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    receipt = dict(pid=os.getpid(), creation=str((created.dwHighDateTime << 32) | created.dwLowDateTime),
                   exe=image.value, root=str(root), entry=str(Path(__file__).resolve()))
    folder = root / "data" / "run"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"service-{os.getpid()}.json"
    temporary = folder / f"service-{os.getpid()}-{uuid.uuid4().hex}.tmp"
    temporary.write_text(json.dumps(receipt), encoding="utf-8")
    os.replace(temporary, target)
    # No cleanup on exit: stale receipts must fail the creation-time check, never PID alone.
    os.chdir(root / "app" / "zhuniao2")
    sys.path.insert(0, str(root / "app" / "zhuniao2"))
    sys.argv = ["zhuniao"]
    runpy.run_module("zhuniao", run_name="__main__")


if __name__ == "__main__":
    main()

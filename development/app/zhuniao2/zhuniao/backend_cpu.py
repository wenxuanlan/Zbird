"""Optional Windows CPU exclusions for this backend instance, never system-wide."""
from __future__ import annotations

import ctypes
import json
import logging
import os
from pathlib import Path


def allowed_mask(current: int, count: int, prefs: dict) -> int:
    """Only narrow what Windows has already assigned, on a matching topology size."""
    if (not isinstance(prefs, dict) or not 1 <= count <= ctypes.sizeof(ctypes.c_size_t) * 8
            or type(prefs.get("logical_processors")) is not int or prefs["logical_processors"] != count):
        raise ValueError("CPU count mismatch")
    exclude = prefs.get("exclude")
    if not isinstance(exclude, list) or not all(type(i) is int and 0 <= i < count for i in exclude):
        raise ValueError("invalid CPU list")
    for index in exclude:
        current &= ~(1 << index)
    if not current:
        raise ValueError("no CPU left")
    return current


def windows_affinity(mask: int | None = None) -> int:
    """Read back the process mask even when setting it."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, size = ctypes.c_void_p, ctypes.c_size_t
    k.GetCurrentProcess.restype = handle
    process = k.GetCurrentProcess()
    if mask is not None:
        k.SetProcessAffinityMask.argtypes = [handle, size]
        if not k.SetProcessAffinityMask(process, mask):
            raise ctypes.WinError(ctypes.get_last_error())
    current, system = size(), size()
    k.GetProcessAffinityMask.argtypes = [handle, ctypes.POINTER(size), ctypes.POINTER(size)]
    if not k.GetProcessAffinityMask(process, ctypes.byref(current), ctypes.byref(system)):
        raise ctypes.WinError(ctypes.get_last_error())
    return current.value


def apply_local(path: Path) -> int | None:
    if os.name != "nt":
        return None
    try:
        prefs = json.loads(path.read_text(encoding="utf-8-sig"))
        before = windows_affinity()
        target = allowed_mask(before, os.cpu_count() or 0, prefs)
        actual = windows_affinity(target) if target != before else before
        if actual != target:
            raise OSError("unexpected process mask")
        return actual
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError) as exc:
        logging.getLogger(__name__).warning("后端本机 CPU 设置无效或未能核实：%s", type(exc).__name__)
        return None

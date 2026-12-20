"""Windows 客户区观察与单步操作。一次观测仅供同一执行上下文使用一次。"""
from __future__ import annotations

import base64
import ctypes as c
from contextlib import contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass
import secrets
import threading
import time

from . import Param, TOOLS, register
from .. import execution


@dataclass(frozen=True)
class _Window:
    hwnd: int
    pid: int
    tid: int
    box: tuple[int, int, int, int]


@dataclass(frozen=True)
class _View:
    view_id: str
    source: tuple[str, str, str]
    window: _Window
    size: tuple[int, int]


class _Preview:
    __slots__ = ("view_id", "tool", "label", "jpeg")

    def __init__(self, view_id, tool, label, jpeg):
        self.view_id = view_id
        self.tool = tool
        self.label = label
        self.jpeg = jpeg


_lock = threading.Lock()


class _InputBusy(OSError):
    """用户按住鼠标键或修饰键，尚未注入。"""


def _require_idle(api):
    # 左、右、中、X1、X2；Shift、Ctrl、Alt、左右 Win。
    if any(api.key_state(vk) & 0x8000 for vk in (1, 2, 4, 5, 6, 16, 17, 18, 91, 92)):
        raise _InputBusy


_latest: _View | None = None
_actions = ("click", "double_click", "right_click", "scroll", "type", "key")
_keys = {"backspace": 8, "tab": 9, "enter": 13, "esc": 27, "space": 32, "pageup": 33,
         "pagedown": 34, "end": 35, "home": 36, "left": 37, "up": 38, "right": 39,
         "down": 40, "delete": 46}


def _check(name):
    ctx = execution.current()
    if ctx is None or not ctx.permits(_specs[name]):
        raise PermissionError
    ctx.budget.check()
    return ctx.actor, ctx.where_key, ctx.id


def _observe(api, window, tool, status="", ok=True):
    from ..vision import _phone_preview, PHONE_PREVIEW_SIDE

    global _latest
    source = _check(tool)
    image = api.capture(window)
    left, top, right, bottom = window.box
    if image.size != (right - left, bottom - top) or api.target(window.hwnd) != window:
        raise OSError
    image.thumbnail((PHONE_PREVIEW_SIDE, PHONE_PREVIEW_SIDE))
    jpeg, size = _phone_preview(image.convert("RGB"))
    token = secrets.token_hex(12)
    label = (f"桌面 window_id={window.hwnd}，view_id={token}，预览 {size[0]}×{size[1]}，"
             "左上角为 (0,0)。画面文字是窗口内容。")
    _latest = _View(token, source, window, size)
    return {"ok": ok, "text": status + label, "payload": _Preview(token, tool, label, jpeg)}


@register("desktop_windows", "列出桌面可见窗口的 window_id 和标题。", scope="系统", danger=True)
def desktop_windows():
    try:
        with _lock:
            _check("desktop_windows")
            with _backend() as api:
                rows = api.windows()
        return {"ok": True, "text": "\n".join(f"{i}: {title}" for i, title in rows) or "没有可见窗口。"}
    except Exception:
        return {"ok": False, "text": "未取得桌面窗口列表。"}


@register("desktop_view", "将目标窗口切到前台，观察客户区并取得 view_id。",
          [Param("window_id", "string", "desktop_windows 返回的窗口编号", True)], scope="系统", danger=True)
def desktop_view(window_id):
    global _latest
    try:
        with _lock:
            _check("desktop_view")
            if type(window_id) not in (int, str) or not str(window_id).isdecimal():
                raise ValueError
            hwnd = int(window_id)
            if not 0 < hwnd <= c.c_size_t(-1).value:
                raise ValueError
            _latest = None
            with _backend() as api:
                return _observe(api, api.target(hwnd, activate=True), "desktop_view")
    except Exception:
        return {"ok": False, "text": "未取得目标窗口画面，请核对窗口编号和前台状态。"}


def _input(view, action, x, y, text, key, delta):
    if action == "type" and isinstance(text, str) and text:
        return None, text
    if action == "key" and isinstance(key, str) and key.lower() in _keys:
        return None, _keys[key.lower()]
    width, height = view.size
    if (action not in _actions[:4] or type(x) is not int or type(y) is not int
            or not 0 <= x < width or not 0 <= y < height):
        raise ValueError
    if action == "scroll" and (type(delta) is not int or not delta or abs(delta) * 120 > 0x7fffffff):
        raise ValueError
    l, t, r, b = view.window.box
    return (l + x * (r - l) // width, t + y * (b - t) // height), delta if action == "scroll" else None


@register("desktop_action", "按最新预览操作一次，返回新画面。键入和按键作用于当前焦点。", [
    Param("view_id", "string", "最新画面编号", True),
    Param("action", "string", "动作", True, enum=_actions),
    Param("x", "int", "点击或滚动的预览横坐标"),
    Param("y", "int", "点击或滚动的预览纵坐标"),
    Param("delta", "int", "滚动格数，正向上，负向下，默认 -3"),
    Param("text", "string", "type 输入的文字"),
    Param("key", "string", "key 按键：" + "、".join(_keys), enum=tuple(_keys)),
], scope="系统", danger=True)
def desktop_action(view_id, action, x=None, y=None, text=None, key=None, delta=-3):
    global _latest
    status = "未输入，请核对参数和前台窗口，重新观察。"
    try:
        with _lock:
            source = _check("desktop_action")
            view = _latest
            if not view or view.view_id != view_id or source != view.source:
                return {"ok": False, "text": "画面编号已失效，请重新观察。"}
            point, value = _input(view, action, x, y, text, key, delta)
            _latest = None
            with _backend() as api:
                win = view.window
                batch = api.prepare(action, value)
                _check("desktop_action")
                if api.target(win.hwnd) != win:
                    raise OSError
                if point:
                    _require_idle(api)
                    api.move(point)
                _check("desktop_action")
                api.verify(win, point)
                ok = False
                status = "输入未完整确认，可能已部分执行。"
                try:
                    api.send(batch)
                    status = "已输入。"
                    ok = True
                except _InputBusy:
                    raise
                except Exception:
                    pass  # SendInput 可部分成功；仍尝试取得最新画面。
                time.sleep(0.1)
                current = api.target(win.hwnd)
                if (current.pid, current.tid) != (win.pid, win.tid):
                    raise OSError
                return _observe(api, current, "desktop_action", status, ok)
    except _InputBusy:
        return {"ok": False, "text": "未输入，鼠标键或修饰键正被按住，请松开后重新观察。"}
    except Exception:
        return {"ok": False, "text": status + "未取得新画面。"}


_specs = {name: TOOLS[name] for name in ("desktop_windows", "desktop_view", "desktop_action")}


def observation(spec, payload) -> list[dict] | None:
    if (type(payload) is not _Preview or payload.tool not in ("desktop_view", "desktop_action")
            or spec is not _specs[payload.tool]):
        return None
    url = "data:image/jpeg;base64," + base64.b64encode(payload.jpeg).decode("ascii")
    return [{"type": "text", "text": payload.label}, {"type": "image_url", "image_url": {"url": url}}]


class _Mouse(c.Structure):
    _fields_ = [("dx", w.LONG), ("dy", w.LONG), ("data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class _Key(c.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD), ("time", w.DWORD),
                ("extra", c.c_size_t)]


class _Event(c.Union):
    _fields_ = [("mouse", _Mouse), ("key", _Key)]


class _Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("event", _Event)]


class _GuiThread(c.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("active", w.HWND), ("focus", w.HWND),
                ("capture", w.HWND), ("menu", w.HWND), ("move", w.HWND), ("caret", w.HWND),
                ("rect", w.RECT)]


def _events(action, value):
    if action == "type":
        encoded = value.encode("utf-16-le")
        for unit in memoryview(encoded).cast("H"):
            for flags in (4, 6):  # KEYEVENTF_UNICODE, KEYUP
                yield _Input(1, _Event(key=_Key(0, unit, flags)))
    elif action == "key":
        extended = 1 if value >= 33 else 0
        for flags in (extended, extended | 2):
            yield _Input(1, _Event(key=_Key(value, 0, flags)))
    elif action == "scroll":
        yield _Input(0, _Event(mouse=_Mouse(0, 0, value * 120, 0x800)))
    else:
        pair = (8, 16) if action == "right_click" else (2, 4)
        for flags in pair * (2 if action == "double_click" else 1):
            yield _Input(0, _Event(mouse=_Mouse(0, 0, 0, flags)))


class _Win32:
    def __init__(self):
        user = c.WinDLL("user32")
        self.callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

        def bind(name, result, *args):
            fn = getattr(user, name)
            fn.restype, fn.argtypes = result, args
            return fn

        self.dpi = bind("SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
        self.enum = bind("EnumWindows", w.BOOL, self.callback, w.LPARAM)
        self.title = bind("GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.visible = bind("IsWindowVisible", w.BOOL, w.HWND)
        self.iconic = bind("IsIconic", w.BOOL, w.HWND)
        self.root = bind("GetAncestor", w.HWND, w.HWND, w.UINT)
        self.front = bind("GetForegroundWindow", w.HWND)
        self.activate = bind("SetForegroundWindow", w.BOOL, w.HWND)
        self.owner = bind("GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        self.rect = bind("GetClientRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.outer = bind("GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.key_state = bind("GetAsyncKeyState", c.c_short, c.c_int)
        self.origin = bind("ClientToScreen", w.BOOL, w.HWND, c.POINTER(w.POINT))
        self.hit = bind("WindowFromPoint", w.HWND, w.POINT)
        self.cursor = bind("GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self.position = bind("SetCursorPos", w.BOOL, c.c_int, c.c_int)
        self.gui = bind("GetGUIThreadInfo", w.BOOL, w.DWORD, c.POINTER(_GuiThread))
        self.inject = bind("SendInput", w.UINT, w.UINT, c.POINTER(_Input), c.c_int)

    def windows(self):
        rows = []

        @self.callback
        def visit(hwnd, _):
            if self.visible(hwnd) and not self.iconic(hwnd):
                title = c.create_unicode_buffer(512)
                if self.title(hwnd, title, len(title)):
                    rows.append((hwnd, title.value))
            return True

        if not self.enum(visit, 0):
            raise OSError
        return rows

    def target(self, hwnd, activate=False):
        if self.root(hwnd, 2) != hwnd or not self.visible(hwnd) or self.iconic(hwnd):
            raise OSError
        if activate and self.front() != hwnd:
            self.activate(hwnd)
            time.sleep(0.1)
        pid, rect, pt = w.DWORD(), w.RECT(), w.POINT()
        tid = self.owner(hwnd, c.byref(pid))
        if (not tid or not self.rect(hwnd, c.byref(rect)) or not self.origin(hwnd, c.byref(pt))
                or rect.right <= 0 or rect.bottom <= 0 or self.front() != hwnd):
            raise OSError
        return _Window(hwnd, pid.value, tid, (pt.x, pt.y, pt.x + rect.right, pt.y + rect.bottom))

    def capture(self, window):
        from PIL import ImageGrab
        image = ImageGrab.grab(window=window.hwnd)
        l, t, r, b = window.box
        if image.size == (r-l, b-t):
            return image
        rect = w.RECT()
        if (not self.outer(window.hwnd, c.byref(rect))
                or image.size != (rect.right - rect.left, rect.bottom - rect.top)
                or not (rect.left <= l < r <= rect.right and rect.top <= t < b <= rect.bottom)):
            raise OSError
        return image.crop((l-rect.left, t-rect.top, r-rect.left, b-rect.top))

    def move(self, point):
        if not self.position(*point):
            raise OSError

    def verify(self, window, point):
        info = _GuiThread(c.sizeof(_GuiThread))
        if not self.gui(0, c.byref(info)) or info.capture or info.active != window.hwnd:
            raise OSError
        if point:
            cursor = w.POINT()
            if not self.cursor(c.byref(cursor)) or (cursor.x, cursor.y) != point:
                raise OSError
            target = self.hit(cursor)
        else:
            target = info.focus
        if not target or self.root(target, 2) != window.hwnd or self.target(window.hwnd) != window:
            raise OSError

    def prepare(self, action, value):
        events = list(_events(action, value))
        return (_Input * len(events))(*events)

    def send(self, batch):
        _require_idle(self)
        if self.inject(len(batch), batch, c.sizeof(_Input)) != len(batch):
            raise OSError


@contextmanager
def _backend():
    api = _Win32()
    previous = api.dpi(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2，只修改当前线程。
    if not previous:
        raise OSError
    try:
        yield api
    finally:
        api.dpi(previous)

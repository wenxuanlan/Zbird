"""宿主 PowerShell 命令：可信主人/有效工作授权直接启动。

propose/decide 保留为旧聊天入口兼容；工具执行不需要逐条批准。
任意已存在 cwd，按当前 Windows 账户运行，不套文件权限档位或 ACL runner。
保留来源身份、有效工作授权、生命周期准入、并发/输出资源界限、取消、
超时与 Job Object 清理；仅终止本模块创建的进程组。导入不创建进程。
"""

from __future__ import annotations

import base64
import ctypes
import math
import os
import re
import shutil
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock, Thread
from typing import Any, Callable

from . import work_authorization, work_grants

# 默认落脚目录：None 跟配置 workspace_dir；测试仍把它 monkeypatch 成临时目录。
# 本模块从不创建它。
HOST_COMMAND_ROOT: Path | None = None


def _command_root() -> Path:
    fixed = HOST_COMMAND_ROOT
    if fixed is not None:
        return Path(fixed)
    from .paths import get_paths

    return get_paths().workspace_dir

PENDING_TTL_S = 300.0       # 待批提案 5 分钟过期
PENDING_MAX = 16            # 待批最多 16 个
JOBS_MAX = 4                # 同时最多 4 个作业
DONE_KEEP = 32              # 终态作业只留最近 32 个
MONITOR_JOBS = DONE_KEEP + JOBS_MAX  # 观察页最多回看 36 个：32 个终态 + 4 个并发

OUTPUT_CAP = 64 * 1024      # 输出只留最后 64KiB
OUTPUT_SHOW = 2400          # status text 里展示的尾部字符数
TEXT_MAX = 3400             # 提案 text 硬上限（< brain 的 3600 截断线）

RUNNING, EXITCODE, TIMEOUT, CANCELLED, FAILED = "running", "exitcode", "timeout", "cancelled", "failed"
TERMINAL = (EXITCODE, TIMEOUT, CANCELLED, FAILED)

_WINDOWS = sys.platform.startswith("win")
_POLL_S = 0.2               # 看门狗轮询，决定取消/停机的响应速度
_REAP_GRACE_S = 5.0         # 终止整组后真实等归零的上限
_HIDE_GRACE_S = 1.0         # 等 reader 线程收尾的上限

# ---- Win32 常量（纯数字，导入无副作用）----
_CREATE_SUSPENDED = 0x00000004
_CREATE_NO_WINDOW = 0x08000000
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESTDHANDLES = 0x00000100
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_HANDLE_FLAG_INHERIT = 0x00000001
_WAIT_OBJECT_0, _WAIT_TIMEOUT, _WAIT_FAILED = 0, 0x102, 0xFFFFFFFF
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_BROKEN_PIPE = 109
_GENERIC_READ, _GENERIC_WRITE = 0x80000000, 0x40000000
_FILE_SHARE_READ_WRITE = 0x00000003
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_INHERIT_SA = 0x01          # SECURITY_ATTRIBUTES.bInheritHandle 内部标记，见 _Win32._sa()

# 模块级状态：导入时只有空容器，不碰 I/O、不起线程。
# ponytail: 一把进程内 RLock 只串行本进程的注册表；跨机器/跨恶意进程的隔离靠 Job Object 与操作系统，不靠这把锁。
_LOCK = RLock()
_ADMISSION = False          # 默认关闭：由 ServiceOwner.open_admission() 显式打开
_PENDING: dict[str, _Proposal] = {}
_JOBS: dict[str, _Job] = {}
_DONE: deque[str] = deque()
_API: Any = None            # 惰性 Win32 封装；测试可整对象替换成假实现
_MONOTONIC = time.monotonic


# 输出尾部按「口令类 key 名」尽力打码：这是缩小泄漏面的最佳努力，不是保证——
# 裸 key、自定义格式、编码过的内容都可能不命中。输出只进主人的 status 回执，不自动
# 外发到任何远端。command 提案原文不脱敏（主人要看真正将执行的内容才能决定），
# 审计里这三个工具整段删（textutil.tool_record）。
_SECRET_KEY = r"(?:pass(?:word|wd)|pwd|token|secret|api[_-]?key|apikey|access[_-]?key|private[_-]?key|authorization|credential|cookie)"
# 键可以带 JSON 引号（"token": "synthetic"），值可以是带转义的 JSON 串、单引号串或裸值。
_SECRET_RE = re.compile(
    rf"""(?i)(["']?)\b({_SECRET_KEY})\b(["']?)(\s*[:=]\s*)("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|[^\s,;]+)"""
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")


def _redact(text: str) -> str:
    """尽力脱敏（非保证）：保留 key 名，只把值换成 ***。"""

    if not text:
        return text
    text = _SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}***", text)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)}***", text)


class _Bad(Exception):
    """内部校验/系统调用失败：转成结构化返回，不把系统原文喂给模型。"""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.text = text


def _ok(text: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": True, "text": text, "payload": payload, "error_code": ""}


def _fail(code: str, text: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "text": text, "payload": payload, "error_code": code}


def _now() -> float:
    return _MONOTONIC()


# ---------------------------------------------------------------- 结构体


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_ulong),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_ulong),
        ("dwY", ctypes.c_ulong),
        ("dwXSize", ctypes.c_ulong),
        ("dwYSize", ctypes.c_ulong),
        ("dwXCountChars", ctypes.c_ulong),
        ("dwYCountChars", ctypes.c_ulong),
        ("dwFillAttribute", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("wShowWindow", ctypes.c_ushort),
        ("cbReserved2", ctypes.c_ushort),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_ulong),
        ("dwThreadId", ctypes.c_ulong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_ulong),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_ulong),
        ("TotalProcesses", ctypes.c_ulong),
        ("ActiveProcesses", ctypes.c_ulong),
        ("TotalTerminatedProcesses", ctypes.c_ulong),
    ]


class _Win32:
    """ctypes 封装的 Win32 调用面。测试可整体替换成假实现（见 tests）。"""

    def __init__(self) -> None:
        from ctypes import wintypes

        self.w = wintypes
        self.HANDLE, self.DWORD, self.BOOL = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32 = k32
        H, D, B = self.HANDLE, self.DWORD, self.BOOL
        sa_p = ctypes.POINTER(SECURITY_ATTRIBUTES)
        k32.CreatePipe.argtypes = [ctypes.POINTER(H), ctypes.POINTER(H), sa_p, D]
        k32.CreatePipe.restype = B
        k32.SetHandleInformation.argtypes = [H, D, D]
        k32.SetHandleInformation.restype = B
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, D, D, sa_p, D, D, H]
        k32.CreateFileW.restype = H
        k32.CloseHandle.argtypes = [H]
        k32.CloseHandle.restype = B
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = H
        k32.SetInformationJobObject.argtypes = [H, ctypes.c_int, ctypes.c_void_p, D]
        k32.SetInformationJobObject.restype = B
        k32.AssignProcessToJobObject.argtypes = [H, H]
        k32.AssignProcessToJobObject.restype = B
        k32.TerminateJobObject.argtypes = [H, wintypes.UINT]
        k32.TerminateJobObject.restype = B
        k32.TerminateProcess.argtypes = [H, wintypes.UINT]
        k32.TerminateProcess.restype = B
        k32.QueryInformationJobObject.argtypes = [H, ctypes.c_int, ctypes.c_void_p, D, ctypes.POINTER(D)]
        k32.QueryInformationJobObject.restype = B
        k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                       B, D, ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.POINTER(STARTUPINFOEXW), ctypes.POINTER(PROCESS_INFORMATION)]
        k32.CreateProcessW.restype = B
        k32.ResumeThread.argtypes = [H]
        k32.ResumeThread.restype = D
        k32.WaitForSingleObject.argtypes = [H, D]
        k32.WaitForSingleObject.restype = D
        k32.GetExitCodeProcess.argtypes = [H, ctypes.POINTER(D)]
        k32.GetExitCodeProcess.restype = B
        k32.PeekNamedPipe.argtypes = [H, ctypes.c_void_p, D, ctypes.c_void_p, ctypes.POINTER(D), ctypes.c_void_p]
        k32.PeekNamedPipe.restype = B
        k32.ReadFile.argtypes = [H, ctypes.c_void_p, D, ctypes.POINTER(D), ctypes.c_void_p]
        k32.ReadFile.restype = B
        k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, D, D, ctypes.POINTER(ctypes.c_size_t)]
        k32.InitializeProcThreadAttributeList.restype = B
        k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, D, ctypes.c_size_t, ctypes.c_void_p,
                                                  ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        k32.UpdateProcThreadAttribute.restype = B
        k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        k32.DeleteProcThreadAttributeList.restype = None

    # -- 句柄
    @staticmethod
    def _sa(inherit: bool) -> SECURITY_ATTRIBUTES:
        return SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, 1 if inherit else 0)

    def create_pipe(self) -> tuple[int, int]:
        read, write = self.HANDLE(), self.HANDLE()
        sa = self._sa(True)
        if not self.k32.CreatePipe(ctypes.byref(read), ctypes.byref(write), ctypes.byref(sa), 0):
            raise _Bad("win32_pipe_failed", f"创建输出管道失败（Win32 {ctypes.get_last_error()}）。")
        return int(read.value), int(write.value)

    def open_null(self) -> int:
        sa = self._sa(True)
        handle = self.k32.CreateFileW("NUL", _GENERIC_READ | _GENERIC_WRITE, _FILE_SHARE_READ_WRITE,
                                      ctypes.byref(sa), _OPEN_EXISTING, 0, None)
        if not handle or handle == _INVALID_HANDLE:
            raise _Bad("win32_null_failed", f"打开 NUL 设备失败（Win32 {ctypes.get_last_error()}）。")
        return int(handle)

    def hide_read_end(self, handle: int) -> None:
        if not self.k32.SetHandleInformation(handle, _HANDLE_FLAG_INHERIT, 0):
            raise _Bad("win32_inherit_failed", "清除读端继承标记失败。")

    def close(self, *handles: int) -> None:
        for handle in handles:
            if handle:
                self.k32.CloseHandle(handle)

    # -- 作业
    def create_job(self) -> int:
        job = self.k32.CreateJobObjectW(None, None)
        if not job or job == _INVALID_HANDLE:
            raise _Bad("win32_job_failed", f"创建作业对象失败（Win32 {ctypes.get_last_error()}）。")
        return int(job)

    def set_kill_on_close(self, job: int) -> None:
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                ctypes.byref(info), ctypes.sizeof(info)):
            raise _Bad("job_limit_failed", f"设置作业 KILL_ON_JOB_CLOSE 失败（Win32 {ctypes.get_last_error()}）。")

    def assign(self, job: int, proc: int) -> bool:
        return bool(self.k32.AssignProcessToJobObject(job, proc))

    def terminate_job(self, job: int) -> None:
        if job:
            self.k32.TerminateJobObject(job, 1)

    def terminate_process(self, proc: int) -> None:
        if proc:
            self.k32.TerminateProcess(proc, 1)

    def active(self, job: int) -> int:
        if not job:
            return 0
        info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        if not self.k32.QueryInformationJobObject(job, _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                                                  ctypes.byref(info), ctypes.sizeof(info), None):
            raise _Bad("win32_job_query_failed", f"查询作业进程数失败（Win32 {ctypes.get_last_error()}）。")
        return int(info.ActiveProcesses)

    # -- 进程
    def spawn(self, cmdline: str, cwd: str, stdin_h: int, stdout_h: int) -> tuple[int, int, int]:
        k32 = self.k32
        size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or size.value <= 0:
            raise _Bad("win32_attr_failed", "初始化句柄白名单失败。")
        buf = ctypes.create_string_buffer(size.value)
        if not k32.InitializeProcThreadAttributeList(ctypes.cast(buf, ctypes.c_void_p), 1, 0,
                                                     ctypes.byref(size)):
            raise _Bad("win32_attr_failed", f"初始化句柄白名单失败（Win32 {ctypes.get_last_error()}）。")
        try:
            # 只让子进程继承 stdin/输出管道的写端；bInheritHandles=TRUE 会继承进程里所有可继承句柄，
            # 白名单把范围压到这两个，避免别的线程/库的可继承句柄漏进子进程。
            handles = (self.HANDLE * 2)(stdin_h, stdout_h)
            if not k32.UpdateProcThreadAttribute(ctypes.cast(buf, ctypes.c_void_p), 0,
                                                 _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                 ctypes.cast(handles, ctypes.c_void_p),
                                                 ctypes.sizeof(handles), None, None):
                raise _Bad("win32_attr_failed", f"设置句柄白名单失败（Win32 {ctypes.get_last_error()}）。")
            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput = stdin_h
            si.StartupInfo.hStdOutput = stdout_h
            si.StartupInfo.hStdError = stdout_h
            si.lpAttributeList = ctypes.cast(buf, ctypes.c_void_p)
            pi = PROCESS_INFORMATION()
            command = ctypes.create_unicode_buffer(cmdline)
            flags = _CREATE_SUSPENDED | _CREATE_NO_WINDOW | _EXTENDED_STARTUPINFO_PRESENT
            if not k32.CreateProcessW(None, command, None, None, True, flags, None, cwd,
                                     ctypes.byref(si), ctypes.byref(pi)):
                raise _Bad("spawn_failed", f"创建进程失败（Win32 {ctypes.get_last_error()}），未执行。")
            return int(pi.hProcess), int(pi.hThread), int(pi.dwProcessId)
        finally:
            k32.DeleteProcThreadAttributeList(ctypes.cast(buf, ctypes.c_void_p))

    def resume(self, thread: int) -> bool:
        return int(self.k32.ResumeThread(thread)) != 0xFFFFFFFF

    def wait(self, proc: int, ms: int) -> int:
        return int(self.k32.WaitForSingleObject(proc, max(0, int(ms))))

    def exit_code(self, proc: int) -> int:
        code = self.DWORD(0)
        if not self.k32.GetExitCodeProcess(proc, ctypes.byref(code)):
            raise _Bad("win32_exit_failed", f"读取退出码失败（Win32 {ctypes.get_last_error()}）。")
        return int(code.value)

    def peek(self, handle: int) -> int:
        avail = self.DWORD(0)
        if not self.k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
            return -1
        return int(avail.value)

    def read(self, handle: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(max(1, int(size)))
        got = self.DWORD(0)
        if not self.k32.ReadFile(handle, ctypes.cast(buf, ctypes.c_void_p), max(1, int(size)),
                                 ctypes.byref(got), None):
            if ctypes.get_last_error() == _ERROR_BROKEN_PIPE:
                return b""
            return b""
        return buf.raw[: int(got.value)]


def _api() -> Any:
    global _API
    if _API is None:
        _API = _Win32()
    return _API


# ---------------------------------------------------------------- 记录


@dataclass(frozen=True)
class _Proposal:
    token: str
    command: str
    cwd: str
    timeout_s: int
    actor: str
    where_key: str
    expires_at: float
    file_policy: work_grants.Selection
    main_owner: object | None = field(default=None, repr=False)
    executor_id: str = field(default="", repr=False)


@dataclass
class _Job:
    jid: str
    actor: str
    where_key: str
    command: str
    cwd: str
    timeout_s: int
    started_at: float
    started_wall: float
    status: str = RUNNING
    exit_code: int | None = None
    error: str = ""
    output: bytes = b""
    proc: int = 0
    job_h: int = 0
    read_h: int = 0
    write_h: int = 0
    null_h: int = 0
    finished_at: float = 0.0
    cleaned: bool = False
    reaped: bool = False
    cancel_requested: bool = False
    starting: bool = False      # 已登记、还没跑起来：shutdown 期间要能看见这份归属
    started: bool = False       # ResumeThread 成功过：之后失败不许谎称「未执行」
    reader: Any = None          # 输出线程；必须 join 成功才敢关读句柄
    watcher: Any = None         # 看门狗线程：作业收尾的唯一所有者
    file_policy: work_grants.Selection | None = None
    main_owner: object | None = field(default=None, repr=False)
    executor_id: str = field(default="", repr=False)
    completion_seen: bool = False

    def belongs_to(self, actor, where_key):
        return _belongs(self, actor, where_key)

def _live_count() -> int:
    """占并发名额的作业：还在跑，或者终态但没确认清理（没清干净不能悄悄让位）。"""

    return sum(1 for job in _JOBS.values() if job.status == RUNNING or not job.cleaned)


def _uncleaned() -> list[str]:
    return [job.jid for job in _JOBS.values() if job.status == RUNNING or not job.cleaned]


def _purge_expired(now: float) -> None:
    for token in [t for t, prop in _PENDING.items() if now >= prop.expires_at]:
        _PENDING.pop(token, None)


def _prune_locked() -> None:
    """终态只留最近 DONE_KEEP 个；未清理的作业一律不丢（所有权必须保留给 shutdown 重试）。"""

    while len(_DONE) > DONE_KEEP:
        dropped = False
        for index, jid in enumerate(_DONE):
            job = _JOBS.get(jid)
            if job is not None and (job.status == RUNNING or not job.cleaned):
                continue
            _JOBS.pop(jid, None)
            del _DONE[index]
            dropped = True
            break
        if not dropped:
            return


def _finish_locked(job: "_Job") -> None:
    if job.jid in _DONE:
        _DONE.remove(job.jid)
    _DONE.append(job.jid)
    _prune_locked()


def _identity(actor: Any, where_key: Any) -> str:
    """校验真实执行身份与会话标识的类型、长度及非空。"""

    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        return "actor 为空或无效"
    if where_key == "" and (_main_owner(actor, where_key) is not None or _executor_id(actor, where_key)):
        return ""
    if not isinstance(where_key, str) or not where_key.strip() or len(where_key) > 256:
        return "会话标识（where_key）为空或无效"
    return ""


# ---------------------------------------------------------------- 路径


def _resolve_cwd(raw: Any) -> Path:
    """工作目录只是落脚点：接受任意已存在目录，不限制根目录或链接。"""
    if raw is not None and not isinstance(raw, str):
        raise _Bad("bad_cwd", "cwd 必须是字符串或空。")
    if raw and "\x00" in raw:
        raise _Bad("bad_cwd", "cwd 含 NUL 字符。")
    root = _command_root()
    try:
        candidate = Path(raw) if raw and raw.strip() else root
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve(strict=True)
        if not candidate.is_dir():
            raise _Bad("cwd_not_dir", "工作目录不是目录。")
        return candidate
    except FileNotFoundError as exc:
        raise _Bad("cwd_missing", "工作目录不存在。") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise _Bad("cwd_unavailable", "工作目录不可访问。") from exc


# ---------------------------------------------------------------- 启动/收尾


def _find_shell() -> str:
    exe = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if exe:
        return exe
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    legacy = Path(sysroot) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    try:
        if legacy.is_file():
            return str(legacy)
    except OSError:
        pass
    return ""


def _command_argv(exe: str, command: str) -> list[str]:
    # EncodedCommand 走 UTF-16LE，命令里的中文/引号/换行都不用再转义，shell=False 语义。
    # 前置一行输出编码设置（失败不影响命令本身）：管道里 PowerShell 默认用 OEM 代码页，
    # 不设成 UTF-8 会把中文输出读成乱码；用户命令原文一字不改地跟在后面执行。
    script = ("try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }\r\n"
              + command)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [exe, '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded]


def _command_line(exe: str, command: str) -> str:
    import subprocess
    return subprocess.list2cmdline(_command_argv(exe, command))


def _close_start_handles(job: _Job) -> None:
    try:
        api = _api()
    except Exception:  # noqa: BLE001 - 关句柄失败不能盖住原始错误
        return
    for name in ("proc", "read_h", "write_h", "null_h", "job_h"):
        handle = getattr(job, name)
        if handle:
            try:
                api.close(handle)
            except Exception:  # noqa: BLE001
                pass
            setattr(job, name, 0)


def _wait_group(job: _Job, api: Any, limit: float) -> bool:
    """真实等 Job 的 ActiveProcesses 归零；期间持续重发 TerminateJobObject。"""

    end = _now() + max(0.0, limit)
    while True:
        if not job.job_h:
            return True
        try:
            active = api.active(job.job_h)
        except Exception:  # noqa: BLE001 - 查不到就算没清干净
            return False
        if active == 0:
            return True
        if _now() >= end:
            return False
        try:
            api.terminate_job(job.job_h)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.05)


def _drain(job: _Job) -> None:
    """持续排空输出：每个 chunk 立刻更新尾部（运行中也能看到），超过 64KiB 只丢最旧字节。

    绝不因为「有上限」就停止读取——不读管道满了会卡死子进程。退出条件只有两个：
    读端坏掉，或者看门狗已确认整组归零（reaped）且管道里没有剩余数据。
    """

    api = _api()
    buf = bytearray()
    try:
        while True:
            try:
                avail = api.peek(job.read_h)
            except Exception:  # noqa: BLE001
                break
            if avail < 0:
                break
            if avail:
                try:
                    chunk = api.read(job.read_h, min(avail, 65536))
                except Exception:  # noqa: BLE001
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > OUTPUT_CAP:
                    del buf[: len(buf) - OUTPUT_CAP]
                with _LOCK:
                    job.output = bytes(buf)
                continue
            if job.reaped:
                break
            time.sleep(0.01)
    finally:
        with _LOCK:
            job.output = bytes(buf)


def _close_all(job: _Job, api: Any) -> bool:
    """关句柄的唯一入口：锁内用 cleaned 标志仲裁，谁先抢到谁关，绝不双关同一句柄。"""

    with _LOCK:
        if job.cleaned:
            return True
        job.cleaned = True
        handles = (job.proc, job.read_h, job.job_h)
        job.proc = job.read_h = job.job_h = 0
    for handle in handles:
        if handle:
            try:
                api.close(handle)
            except Exception:  # noqa: BLE001
                pass
    return True


def _mark_cleaned(job: _Job, api: Any) -> bool:
    """只有终态、且 reader 线程真的退出之后才允许关句柄（还在读时关会丢尾部输出）。"""

    with _LOCK:
        if job.cleaned:
            return True
        if job.status == RUNNING:
            return False
        reader = job.reader
        if reader is not None and reader.is_alive():
            return False
    return _close_all(job, api)


def _settle(job: _Job, api: Any, wait_s: float) -> bool:
    """终止整组 → 等 ActiveProcesses 归零 → 等独立 proc 真退出 → reader 收尾 → 才关句柄。

    任何一步没确认都返回 False，句柄与作业记录原样保留（unclean），交给下一次 shutdown 重试。
    调用者：看门狗（唯一常规所有者）与「看门狗没起来的启动失败/兜底 shutdown」。
    """

    end = _now() + max(0.0, wait_s)
    if not job.job_h and not job.proc:
        return _close_all(job, api)
    if job.proc:
        # 悬停/未归组的进程 Job 管不到，必须单独 TerminateProcess，否则永远等不到归零。
        try:
            api.terminate_process(job.proc)
        except Exception:  # noqa: BLE001
            pass
    if job.job_h:
        try:
            api.terminate_job(job.job_h)
        except Exception:  # noqa: BLE001
            pass
    if not _wait_group(job, api, max(0.05, end - _now())):
        return False
    if job.proc:
        # WaitForSingleObject 才是「进程真的不在了」的证据；等不到不等于退出。
        try:
            code = api.wait(job.proc, max(0, int((end - _now()) * 1000)) or 1)
        except Exception:  # noqa: BLE001
            return False
        if code != 0:  # WAIT_OBJECT_0
            return False
    job.reaped = True
    reader = job.reader
    if reader is not None and reader.is_alive():
        reader.join(max(0.2, end - _now()))
        if reader.is_alive():
            return False
    return _close_all(job, api)


def _watch(job: _Job) -> None:
    api = _api()
    deadline = job.started_at + job.timeout_s
    outcome = EXITCODE
    exit_code: int | None = None
    try:
        while True:
            if job.cancel_requested:
                outcome = CANCELLED
                break
            remaining = deadline - _now()
            if remaining <= 0:
                outcome = TIMEOUT
                break
            try:
                waited = api.wait(job.proc, int(min(remaining, _POLL_S) * 1000) or 1)
            except Exception:  # noqa: BLE001
                outcome = FAILED
                break
            if waited == _WAIT_OBJECT_0:
                break
            if waited == _WAIT_FAILED:
                outcome = FAILED
                break
        if outcome == EXITCODE:
            # 父进程退出不等于整组干净：组里还有活进程就先终止，再真实等归零。
            try:
                left = api.active(job.job_h) if job.job_h else 0
            except Exception:  # noqa: BLE001
                left = 1
            if left > 0:
                try:
                    api.terminate_job(job.job_h)
                except Exception:  # noqa: BLE001
                    pass
            try:
                exit_code = api.exit_code(job.proc) if job.proc else None
            except Exception:  # noqa: BLE001
                outcome = FAILED
                exit_code = None
        else:
            try:
                api.terminate_job(job.job_h)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 - 看门狗自己出错也必须落终态，不能永远 running
        outcome, exit_code = FAILED, None
        if job.job_h:
            try:
                api.terminate_job(job.job_h)
            except Exception:  # noqa: BLE001
                pass
    if job.cancel_requested and outcome == TIMEOUT:
        outcome = CANCELLED  # 取消请求卡在超时边界上：按取消记账
    try:
        _settle(job, api, _REAP_GRACE_S)
    except Exception:  # noqa: BLE001
        pass
    # 终态写在整组归零 + reader 收尾之后：不拿「父进程刚退出」冒充「整组干净」。
    with _LOCK:
        job.status = outcome
        job.exit_code = exit_code if outcome == EXITCODE else None
        if outcome == FAILED and not job.error:
            job.error = "watcher_failed"
        job.finished_at = _now()
        _finish_locked(job)


def _start(job: _Job, cwd: Path) -> None:
    """启动入口：starting 标志从注册一直盖到启动结束（含所有失败路径）。"""

    try:
        _start_impl(job, cwd)
    finally:
        job.starting = False


def _start_impl(job: _Job, cwd: Path) -> None:
    """先建 Job，再 CREATE_SUSPENDED 创建进程，归组成功才 resume；失败路径自己收尾。

    每个失败路径都必须把句柄/进程收干净，并把 job.cleaned 设成「确认过的结果」：
    确认不了就保持 False，由 decide 如实回报、交给 shutdown 重试——不许为了好看谎称未执行。
    """

    exe = _find_shell()
    api = _api()
    proc = 0
    thread = 0
    try:  # 整个启动过程都在 starting=True 下：shutdown 只看不等、不碰这些句柄
        if not exe:
            job.cleaned = True
            raise _Bad("shell_missing", "找不到 PowerShell（pwsh.exe 与系统 WindowsPowerShell 都没有）")
        job.job_h = api.create_job()
        api.set_kill_on_close(job.job_h)
        job.read_h, job.write_h = api.create_pipe()
        job.null_h = api.open_null()
        api.hide_read_end(job.read_h)
        with _LOCK:  # 与 shutdown 同锁协调：准入一关就绝不再创建进程
            if not _ADMISSION or job.cancel_requested:
                raise _Bad("admission_closed", "执行准入已关闭")
            proc, thread, _pid = api.spawn(_command_line(exe, job.command), str(cwd),
                                           job.null_h, job.write_h)
    except _Bad:
        _close_start_handles(job)
        job.cleaned = True
        raise
    except BaseException as exc:  # noqa: BLE001 - 进程还没创建，收干净后如实报失败
        _close_start_handles(job)
        job.cleaned = True
        raise _Bad("spawn_failed", f"创建进程失败（{type(exc).__name__}）") from exc
    job.proc = proc  # spawn 一返回就记下：之后关副本/归组/恢复任何一步抛异常都能被 _settle 收走
    try:
        try:
            # 父进程持有的副本用完就关；子进程已有自己的一份。
            api.close(job.write_h)
            job.write_h = 0
            api.close(job.null_h)
            job.null_h = 0
            if not api.assign(job.job_h, proc):
                raise _Bad("job_assign_failed", "作业对象分配失败")
            if not api.resume(thread):
                raise _Bad("resume_failed", "恢复线程失败")
            job.started = True
            reader = Thread(target=_drain, args=(job,), name=f"host-cmd-drain-{job.jid}", daemon=True)
            reader.start()
            job.reader = reader
            watcher = Thread(target=_watch, args=(job,), name=f"host-cmd-watch-{job.jid}", daemon=True)
            job.watcher = watcher
            watcher.start()
        finally:
            api.close(thread)  # 线程句柄只在这里关一次
    except BaseException as exc:  # noqa: BLE001 - 进程已创建：任何一步炸都要终止并等真实退出
        job.cleaned = _settle(job, api, _REAP_GRACE_S)
        if isinstance(exc, _Bad):
            raise
        raise _Bad("start_failed", f"启动阶段失败（{type(exc).__name__}）") from exc


# ---------------------------------------------------------------- 对外 API


def _main_owner(actor, where_key):
    from .execution import current, job_owner
    ctx = current()
    if ctx is not None and (ctx.actor, ctx.where_key) == (actor, where_key):
        return job_owner(ctx)
    return None


def _executor_id(actor, where_key):
    from .execution import current, executor_id
    ctx = current()
    return executor_id(ctx) if ctx and (ctx.actor, ctx.where_key) == (actor, where_key) else ""


def _belongs(record, actor, where_key):
    owner = _main_owner(actor, where_key)
    if record.main_owner is not None or owner is not None:
        return record.main_owner is owner
    delegate = _executor_id(actor, where_key)
    if record.executor_id or delegate:
        return bool(delegate) and record.executor_id == delegate
    # Only legacy callers without a principal use the original exact address.
    return (record.actor, record.where_key) == (actor, where_key)


def _current_file_policy() -> work_grants.Selection:
    from .execution import current
    context = current()
    return context.file_policy if context is not None else work_grants.snapshot()


def propose(command: str, cwd: str, *, actor: str, where_key: str, timeout_s: int = 300) -> dict[str, Any]:
    """只登记提案，不执行。返回 token，由主人手动 /批准命令 或 /拒绝命令。"""

    bad = _identity(actor, where_key)
    if bad:
        return _fail("identity_required", f"不能提案：{bad}。")
    if not _WINDOWS:
        return _fail("unsupported_platform", "宿主命令只在 Windows 上可用，本机不是 Windows，不可用。")
    if not isinstance(command, str) or not command.strip():
        return _fail("bad_command", "命令不能为空。")
    if "\x00" in command:
        return _fail("bad_command", "命令含 NUL 字符。")
    if type(timeout_s) is not int or timeout_s < 1:
        return _fail("bad_timeout", "timeout_s 必须是正整数。")
    try:
        resolved = _resolve_cwd(cwd)
    except _Bad as exc:
        return _fail(exc.code, f"工作目录不合规：{exc.text}")
    policy = _current_file_policy()
    token = uuid.uuid4().hex
    now = _now()
    with _LOCK:
        if not _ADMISSION:
            return _fail("admission_closed", "执行准入已关闭，现在不能提案（先由服务主人打开准入）。")
        _purge_expired(now)
        if len(_PENDING) >= PENDING_MAX:
            return _fail("pending_full", f"待批提案已满 {PENDING_MAX} 个，先处理或等过期再提。")
        if _live_count() >= JOBS_MAX:
            return _fail("jobs_full", f"并发作业已满 {JOBS_MAX} 个，等结束再提案。")
        _PENDING[token] = _Proposal(token, command, str(resolved), timeout_s, actor, where_key,
                                    now + PENDING_TTL_S, policy, _main_owner(actor, where_key),
                                    _executor_id(actor, where_key))
    text = (
        f"命令提案 token={token}\n"
        f"批准：/批准命令 {token}\n"
        f"拒绝：/拒绝命令 {token}\n"
        f"工作目录：{resolved}\n"
        f"超时：{timeout_s} 秒（到点终止整个进程组）\n"
        f"命令原文（批准后原样执行，一字不改）：\n{command}\n"
        "风险：批准后按本账户权限执行，这不是沙箱，命令可以访问工作目录以外的位置；"
        "若命令会碰工作目录外的东西，提案里必须写明并人工确认。系统无法判断命令语义，"
        "只能记录、执行并收尾进程，不能保证命令只做它声称的事。"
    )
    payload = {"token": token, "command": command, "cwd": str(resolved),
               "timeout_s": timeout_s, "expires_s": int(PENDING_TTL_S)}
    return _ok(text[:TEXT_MAX], payload)


def decide(token: str, approve: bool, *, actor: str, where_key: str,
           _before_start: Callable[[], None] | None = None) -> dict[str, Any]:
    """主人批准/拒绝。actor+where 严格匹配、原子消费一次；模型没有调用这条路。

    `_before_start` 只给可信调用方（execute_authorized）做授权复核：提案消费之后、
    作业注册之前，以及注册之后、真正创建进程之前，各调一次；抛错就停，命令不执行。
    它不是模型能传的参数（工具参数在 call_spec 里按 ToolSpec 过滤）。
    """

    bad = _identity(actor, where_key)
    if bad:
        return _fail("identity_required", f"不能决定：{bad}。")
    if type(approve) is not bool:
        return _fail("bad_params", "approve 必须是布尔值。")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return _fail("bad_token", "批准令牌格式不对（应为 32 位十六进制）。")
    with _LOCK:
        prop = _PENDING.get(token)
        if prop is None:
            return _fail("token_unknown", "这个批准令牌不存在、已用过或已过期。")
        if not _belongs(prop, actor, where_key):
            return _fail("token_foreign", "这个批准令牌不属于当前执行主体，未消费、未执行。")
        if _now() >= prop.expires_at:
            _PENDING.pop(token, None)
            return _fail("token_expired", "批准令牌已过期（5 分钟），提案作废，未执行。")
        if not _ADMISSION:
            _PENDING.pop(token, None)
            return _fail("admission_closed", "执行准入已关闭，提案作废，未执行。")
        _PENDING.pop(token, None)  # 原子消费：同一个 token 只有一次决定机会
        if not approve:
            return _ok(f"已拒绝：命令没有执行，令牌 {token} 作废。",
                       {"token": token, "jid": "", "approved": False})
        if _live_count() >= JOBS_MAX:
            return _fail("jobs_full", f"并发作业已满 {JOBS_MAX} 个，提案已作废，未执行；稍后重新提案。",
                         {"token": token, "jid": ""})
    gone = _authorization_gone(_before_start, token)
    if gone is not None:
        return gone
    try:
        cwd = _resolve_cwd(prop.cwd)  # 批准到执行之间可能被人换成链接，必须复核
    except _Bad as exc:
        return _fail(exc.code, f"执行前复核工作目录失败，命令未执行：{exc.text}",
                     {"token": token, "jid": ""})

    job = _Job(jid=uuid.uuid4().hex[:16], actor=prop.actor, where_key=prop.where_key, command=prop.command,
               cwd=str(cwd), timeout_s=prop.timeout_s, started_at=_now(), started_wall=time.time(),
               file_policy=prop.file_policy, main_owner=prop.main_owner, executor_id=prop.executor_id)
    job.starting = True  # 注册那一刻就算「启动中」：shutdown 只取消、绝不碰启动句柄
    with _LOCK:
        if not _ADMISSION:
            return _fail("admission_closed", "执行准入已关闭，命令未执行。", {"token": token, "jid": ""})
        if _live_count() >= JOBS_MAX:
            return _fail("jobs_full", f"并发作业已满 {JOBS_MAX} 个，命令未执行。", {"token": token, "jid": ""})
        _JOBS[job.jid] = job
    if _before_start is not None:
        # 注册后、创建进程前再复核：这中间被撤销/到期就立刻停，进程从未创建。
        try:
            _before_start()
        except (_Bad, PermissionError) as exc:
            code = exc.code if isinstance(exc, _Bad) else "authorization_revoked"
            reason = exc.text if isinstance(exc, _Bad) else "授权已失效"
            with _LOCK:
                job.status = FAILED
                job.exit_code = None
                job.error = code
                job.starting = False
                job.finished_at = _now()
                job.cleaned = True  # 进程没创建：这是确认的「未执行」，不是「跑了没清干净」
                _finish_locked(job)
            return _fail(code, f"授权在启动前失效，提案 {token} 已作废，命令未开始执行（进程还没创建）。"
                               f"原因：{reason} jid={job.jid}（只用于对账，未运行）。",
                         {"token": token, "jid": job.jid, "status": FAILED, "cleaned": True})
    try:
        _start(job, cwd)
    except Exception as exc:  # noqa: BLE001 - 创建失败不重试；收尾由 _start 负责，结论必须如实
        code = exc.code if isinstance(exc, _Bad) else "spawn_failed"
        reason = exc.text if isinstance(exc, _Bad) else f"创建阶段异常（{type(exc).__name__}）"
        with _LOCK:
            job.status = FAILED
            job.exit_code = None
            job.error = code
            job.finished_at = _now()
            _finish_locked(job)
        if job.started:
            claim = ("命令已开始运行后才失败，已终止整个进程组。" if job.cleaned
                     else "命令已开始运行后才失败，已请求终止但未确认整组归零。")
        else:
            claim = ("命令未开始运行（进程还没恢复执行），句柄已确认清理。" if job.cleaned
                     else "命令未开始运行（进程还没恢复执行），但清理未确认。")
        if not job.cleaned:
            claim += "保留回收所有权（unclean），请 shutdown 重试。"
        return _fail(code, f"{claim} 原因：{reason} jid={job.jid}",
                     {"token": token, "jid": job.jid, "status": FAILED, "cleaned": job.cleaned})
    return _ok(f"已开始执行：jid={job.jid}（status=running，超时 {job.timeout_s} 秒）。"
               f"用 command_status(jid=\"{job.jid}\") 看进度和输出。",
               {"token": token, "jid": job.jid, "approved": True, "status": RUNNING})


def _authorization_gone(callback: Callable[[], None] | None, token: str) -> dict[str, Any] | None:
    """提案已消费、作业还没注册时的复核：失败就必须停在启动之前。"""

    if callback is None:
        return None
    try:
        callback()
    except (_Bad, PermissionError) as exc:
        code = exc.code if isinstance(exc, _Bad) else "authorization_revoked"
        reason = exc.text if isinstance(exc, _Bad) else "授权已失效"
        return _fail(code, f"授权在启动前失效，提案 {token} 已作废，命令未执行。原因：{reason}",
                     {"token": token, "jid": "", "approved": False})
    return None


def _require_host_grant(grant_id: str, actor: str, where_key: str) -> dict[str, Any]:
    """每次启动前后重新读库：撤销、过期、跨身份或工具范围不符均视为授权失效。"""

    record = work_authorization.require(grant_id, owner=actor, session_id=where_key, tool="run_command")
    return record


def _grant_enforcer(grant_id: str, actor: str, where_key: str) -> Callable[[], None]:
    def check() -> None:
        try:
            _require_host_grant(grant_id, actor, where_key)
        except PermissionError as exc:
            raise _Bad("authorization_revoked", f"授权校验不通过（{exc}）") from exc
    return check


def execute(command: str, cwd: str, *, actor: str, where_key: str,
            timeout_s: int = 300) -> dict[str, Any]:
    """可信主人入口直接启动，复用原子登记与作业清理路径。"""
    prop = propose(command, cwd, actor=actor, where_key=where_key, timeout_s=timeout_s)
    if not prop["ok"]:
        return prop
    return decide(prop["payload"]["token"], True, actor=actor, where_key=where_key)


def execute_authorized(command: str, cwd: str, *, actor: str, where_key: str, grant_id: str,
                       timeout_s: int = 300) -> dict[str, Any]:
    """按一份仍有效的 `/工作授权` 直接执行：预授权启动，不再要人肉 /批准命令。

    只给 execution.preauthorized_context 那条可信路径调用，不是模型工具（模型传不进
    grant_id，也传不进 actor/where_key）。底层仍走 propose → decide 的真实启动路径，
    只是授权在提案前、启动前、注册后各复核一次：任何一次不过就消费提案、不执行，并且
    如实说「未开始执行」而不是「已启动但未清理」。授权到期/撤销只挡新的启动，不会自动
    杀掉已经在跑的进程（要停请 cancel_command，或等超时/生命周期收尾）；授权也不限制
    命令能碰什么，它不是 OS 沙箱，scope_note 只是给人看的说明。
    """

    if not isinstance(grant_id, str) or not grant_id:
        return _fail("authorization_revoked", "缺少工作授权编号，命令未执行。")
    try:
        _require_host_grant(grant_id, actor, where_key)
    except PermissionError as exc:
        return _fail("authorization_revoked",
                     f"工作授权无效，命令未执行（{exc}）。授权只放行这一次启动，"
                     "不代表命令只会动工作目录；已经在跑的作业要用 cancel_command 停。")
    prop = propose(command, cwd, actor=actor, where_key=where_key, timeout_s=timeout_s)
    if prop.get("ok") is not True:
        return prop
    token = str((prop.get("payload") or {}).get("token") or "")
    try:
        _require_host_grant(grant_id, actor, where_key)
    except PermissionError as exc:
        _drop_pending(token)
        return _fail("authorization_revoked",
                     f"工作授权在启动前失效，提案已作废，命令未执行（{exc}）。", {"jid": ""})
    result = decide(token, True, actor=actor, where_key=where_key,
                    _before_start=_grant_enforcer(grant_id, actor, where_key))
    if result.get("ok") is not True:
        return result
    jid = str((result.get("payload") or {}).get("jid") or "")
    return _ok(f"已按工作授权直接执行（预授权启动，不需要再 /批准命令）：jid={jid}，status=running。"
               "授权到期或撤销只挡新的启动，不会自动停掉已经在跑的进程；要停请 cancel_command。",
               {"jid": jid, "status": RUNNING, "grant_id": grant_id})


def _drop_pending(token: Any) -> None:
    """丢掉一条还挂着的提案；只传我们自己刚提回来的 token。"""

    if isinstance(token, str):
        with _LOCK:
            _PENDING.pop(token, None)


def _view(job: _Job, *, with_output: bool = True) -> dict[str, Any]:
    duration = round(job.finished_at - job.started_at, 3) if job.finished_at else None
    view: dict[str, Any] = {
        "jid": job.jid,
        "status": job.status,
        "exit_code": job.exit_code,
        "timeout_s": job.timeout_s,
        "cwd": job.cwd,
        "started_at": job.started_wall,
        "finished_at": (job.started_wall + duration) if duration is not None else None,
        "duration_s": duration,
        "running": job.status == RUNNING,
        "permission_mode": "danger-full-access",
        "command_backend": "current-windows-account",
        "cleaned": job.cleaned,
        "cleanup_pending": not job.cleaned,
    }
    if with_output:
        with _LOCK:
            tail = job.output
        view["output_tail"] = _redact(tail.decode("utf-8", "replace"))[:OUTPUT_CAP]
    return view


def status(jid: str, *, actor: str, where_key: str) -> dict[str, Any]:
    bad = _identity(actor, where_key)
    if bad:
        return _fail("identity_required", f"不能查询：{bad}。")
    if not isinstance(jid, str) or not re.fullmatch(r"[0-9a-f]{8,32}", jid):
        return _fail("bad_jid", "作业号格式不对（十六进制）。")
    with _LOCK:
        job = _JOBS.get(jid)
        if job is None:
            return _fail("jid_unknown", "没有这个作业（可能还在跑但编号不对，或已超出保留上限）。")
        if not job.belongs_to(actor, where_key):
            return _fail("jid_foreign", "这个作业不属于当前执行主体。")
        from .job_notices import phase
        view = _view(job)
        view["job_state"] = phase(job.status, stopping=job.cancel_requested, exit_code=job.exit_code)
    tail = view["output_tail"]
    shown = tail[-OUTPUT_SHOW:]
    head = (f"作业 {job.jid}：{view['status']}"
            + (f"（退出码 {view['exit_code']}）" if view["status"] == EXITCODE else "")
            + (f"（失败：{job.error}）" if job.error and view["status"] == FAILED else ""))
    head += f"\n工作目录：{job.cwd}\n超时：{job.timeout_s} 秒"
    if view["duration_s"] is not None:
        head += f"，耗时 {view['duration_s']} 秒"
    if view["job_state"] == "stopping":
        head += "，已请求停止，仍在运行（command_status 再查）"
    elif view["running"]:
        head += "，仍在运行（command_status 再查）"
    if view["status"] in TERMINAL and view["cleanup_pending"]:
        head += "\n注意：进程清理未确认（cleanup_pending），不能视为安全结束；请 shutdown 重试回收。"
    if tail:
        note = "" if len(tail) <= OUTPUT_SHOW else f"（只显示最后 {OUTPUT_SHOW} 字符，完整尾部 64KiB 在 payload.output_tail）"
        head += f"\n输出{note}：\n{shown}"
    else:
        head += "\n输出：（暂无）"
    return _ok(head, view)


def cancel(jid: str, *, actor: str, where_key: str) -> dict[str, Any]:
    bad = _identity(actor, where_key)
    if bad:
        return _fail("identity_required", f"不能取消：{bad}。")
    if not isinstance(jid, str) or not re.fullmatch(r"[0-9a-f]{8,32}", jid):
        return _fail("bad_jid", "作业号格式不对（十六进制）。")
    with _LOCK:
        job = _JOBS.get(jid)
        if job is None:
            return _fail("jid_unknown", "没有这个作业。")
        if not job.belongs_to(actor, where_key):
            return _fail("jid_foreign", "这个作业不属于当前执行主体。")
        if job.status != RUNNING:
            if not job.cleaned:
                return _fail("unclean",
                             f"作业 {job.jid} 已结束（{job.status}），但进程清理未确认，不能视为安全结束；"
                             "shutdown 会重试回收。",
                             {"jid": job.jid, "status": job.status, "cancel_requested": False,
                              "cleaned": False, "cleanup_pending": True})
            return _ok(f"作业 {job.jid} 已经结束（{job.status}），不需要取消。",
                       {"jid": job.jid, "status": job.status, "cancel_requested": False})
        job.cancel_requested = True
    return _ok(f"已请求取消：jid={job.jid}。看门狗会终止整个进程组，然后等组内进程真正归零；"
               f"用 command_status(jid=\"{job.jid}\") 查最终状态（cancelled）。",
               {"jid": job.jid, "status": RUNNING, "cancel_requested": True})


def open_admission() -> None:
    """打开执行准入。仍有未清理的旧作业时拒绝（不静默放行）。幂等。"""

    global _ADMISSION
    with _LOCK:
        stale = _uncleaned()
        if stale:
            more = "…" if len(stale) > 1 else ""
            raise RuntimeError(f"还有 {len(stale)} 个未清理的旧作业（如 {stale[0]}{more}），拒绝打开准入；"
                               "先 shutdown 清理。")
        _ADMISSION = True


def close_admission() -> None:
    """关闭执行准入：新提案与新批准都停。幂等。"""

    global _ADMISSION
    with _LOCK:
        _ADMISSION = False


def shutdown(deadline: float) -> dict[str, Any]:
    """关闭准入并回收所有作业。deadline 是 time.monotonic() 的绝对期限。

    每次循环都重新算真实剩余时间；返回 clean=False 时不丢任何作业记录，
    可以再次 shutdown(deadline) 重试（句柄/作业所有权都还留着）。
    """

    global _ADMISSION
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("deadline 必须是 time.monotonic() 的有限绝对时间")
    deadline = float(deadline)
    with _LOCK:
        _ADMISSION = False
        dropped = len(_PENDING)
        _PENDING.clear()
        for job in _JOBS.values():
            if job.status == RUNNING:
                job.cancel_requested = True
    api = _api() if _JOBS else None
    while True:
        with _LOCK:
            live = [job for job in _JOBS.values() if job.status == RUNNING or not job.cleaned]
        if not live:
            result = _ok(f"停机完成：待批 {dropped} 个已作废，作业全部清理。",
                         {"pending_dropped": dropped, "running": []})
            result["clean"] = True
            return result
        remaining = deadline - _now()
        if remaining <= 0:
            break
        api = api or _api()
        made_progress = False
        slice_s = min(max(remaining / max(len(live), 1), 0.05), 2.0)
        for job in live:
            job.cancel_requested = True
            if job.starting:
                continue  # 启动中的句柄归 _start；shutdown 不读不关，等它按准入关闭自行收尾
            watcher = job.watcher
            if watcher is not None and watcher.is_alive():
                # 看门狗是常规收尾的唯一所有者：shutdown 只催化并等它，
                # 绝不去关它正在 wait/peek 的句柄（那是双关句柄与丢尾部的来源）。
                if job.job_h:
                    try:
                        api.terminate_job(job.job_h)
                    except Exception:  # noqa: BLE001
                        pass
                watcher.join(slice_s)
                made_progress = True
                continue
            if not job.job_h and not job.proc:
                # 早已确认关句柄的终态残留，或从未创建进程的启动失败：没有线程在等，可直接收。
                if job.status in TERMINAL:
                    made_progress = _mark_cleaned(job, api) or made_progress
                continue
            # 看门狗没起来（启动失败兜底）：shutdown 自己按同一套确认标准收尾。
            if _settle(job, api, slice_s):
                made_progress = True
        if not made_progress:
            time.sleep(min(0.05, max(deadline - _now(), 0.001)))  # 等 starting 作业自己收尾，别 busy spin
    with _LOCK:
        live_ids = _uncleaned()
    payload = {"pending_dropped": dropped, "running": live_ids}
    result = _fail("unclean",
                   f"停机未完成：{len(live_ids)} 个作业仍未清理（{'、'.join(live_ids[:4])}）。"
                   "作业记录与句柄已保留，可再次 shutdown(deadline) 重试。", payload)
    result["clean"] = False
    return result


def snapshot() -> dict[str, Any]:
    """状态快照：未清理的作业（含终态）按 jid 映射，历史单列最近 32 条（无命令原文、无输出）。"""

    with _LOCK:
        jobs = {jid: {"jid": job.jid, "status": job.status, "cleaned": job.cleaned,
                      "timeout_s": job.timeout_s, "cwd": job.cwd,
                      "started_at": job.started_wall, "error": job.error,
                      "actor": job.actor, "where_key": job.where_key}
                for jid, job in _JOBS.items() if job.status == RUNNING or not job.cleaned}
        history = []
        for jid in list(_DONE)[-DONE_KEEP:]:
            job = _JOBS.get(jid)
            if job is None:
                continue
            history.append({"jid": job.jid, "status": job.status, "exit_code": job.exit_code,
                            "cleaned": job.cleaned, "error": job.error,
                            "finished_at": (job.started_wall + round(job.finished_at - job.started_at, 3))
                            if job.finished_at else None,
                            "duration_s": round(job.finished_at - job.started_at, 3) if job.finished_at else None})
        return {"admission_open": _ADMISSION, "pending": len(_PENDING),
                "running": sum(1 for job in jobs.values() if job["status"] == RUNNING),
                "jobs": jobs, "history": history}


def monitor_snapshot() -> dict[str, Any]:
    """桌面任务观察页的只读快照：不放 token/actor/where，不给命令原文。

    pending 只算仍未过期且没被别的操作清掉的提案，不 purge（读接口不改容器）。
    jobs 取 _JOBS 最新的 36 个（含历史与未清理），按登记先后排列；每项复用 _view()，
    再补脱敏后的 title/error/cwd。output_tail 已由 _view() 脱敏并按 64KiB 截断。
    """

    with _LOCK:
        now = _now()
        jobs = []
        for job in list(_JOBS.values())[-MONITOR_JOBS:]:
            view = _view(job)
            view["title"] = _redact(job.command)[:160]
            view["error"] = _redact(job.error)
            view["cwd"] = _redact(job.cwd)
            jobs.append(view)
        return {"admission_open": _ADMISSION,
                "pending": sum(1 for prop in _PENDING.values() if now < prop.expires_at),
                "running": sum(1 for job in _JOBS.values() if job.status == RUNNING),
                "jobs": jobs}


__all__ = [
    "HOST_COMMAND_ROOT",
    "cancel",
    "close_admission",
    "decide",
    "open_admission",
    "propose",
    "monitor_snapshot",
    "shutdown",
    "snapshot",
    "status",
]

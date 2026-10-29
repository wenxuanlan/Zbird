"""Trusted management-only file/command policy; never register select as a model tool.

Commands run as the current Windows account; modes constrain controlled file tools.
File tools enforce their own controlled-directory rules, not an OS sandbox.
The selected boundary persists; each process gets a fresh file-policy generation.
Session authorization is separate and is not granted by selecting a file mode.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import RLock
import uuid
import time

from .paths import get_paths

MODES = ('read-only', 'workspace-write', 'danger-full-access')
DEFAULT_WORKSPACE = str(get_paths().root / "workspace")
WRITE_TOOLS = frozenset({'write_file', 'edit_file', 'move_file', 'trash_file', 'restore_file'})
FILE_TOOLS = WRITE_TOOLS | {'workspace_info', 'list_directory', 'glob_files', 'search_files', 'read_file', 'preview_file_edit'}


class PolicyDenied(PermissionError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Selection:
    mode: str = 'read-only'
    workspace: str = field(default_factory=lambda: str(get_paths().root / "workspace"))
    generation: str = ''
    selected_ms: int = 0
    revision: int = 0


_LOCK = RLock()
_SELECTED: Selection | None = None


def snapshot() -> Selection:
    global _SELECTED
    from .config import hold_workspace_config

    with hold_workspace_config() as state:
        with _LOCK:
            if _SELECTED is None or _SELECTED.revision != state.revision:
                # 根/档位任一变化都换代；revision 不复用，A→B→A 也不会复活旧上下文。
                _SELECTED = Selection(state.mode, state.workspace, uuid.uuid4().hex, revision=state.revision)
            return _SELECTED


def select(mode: str, *, actor: str) -> Selection:
    """Call only after authenticating an explicit user action, never a model request.

    actor is audit attribution, NOT authentication. Every selection invalidates all
    older snapshots, including switching away and back to the same mode.
    """
    if mode not in MODES or not isinstance(actor, str) or not actor.strip():
        raise ValueError('valid permission mode and authenticated actor required')
    global _SELECTED
    from .config import hold_workspace_config, patch_config
    # 顺序统一 config 锁 → 本模块锁，避免与文件工具的另一序反转。
    with hold_workspace_config():
        patch_config({"work_permission_mode": mode})
        # patch 可能改了档位/revision，必须重新取一次稳定快照，不能用 patch 前的。
        with hold_workspace_config() as state:
            with _LOCK:
                _SELECTED = Selection(mode, state.workspace, uuid.uuid4().hex,
                                      time.time_ns() // 1_000_000, revision=state.revision)
                return _SELECTED


def _require_locked(selection: Selection, state, *, write: bool) -> None:
    if selection is not _SELECTED or selection.revision != state.revision:
        raise PolicyDenied('permission_stale', '权限或工作区已变更；旧执行上下文不能继续启动文件或命令操作。')
    if write and selection.mode == 'read-only':
        raise PolicyDenied('permission_read_only', '当前为只读权限，文件未修改。')


def require(selection: Selection, *, write=False, command=False) -> None:
    from .config import hold_workspace_config

    try:
        with hold_workspace_config() as state:
            with _LOCK:
                _require_locked(selection, state, write=write)
    except PolicyDenied:
        raise
    except Exception:
        raise PolicyDenied('permission_stale', '工作区配置读不出来；旧执行上下文不能继续启动文件或命令操作。') from None


@contextmanager
def operation(selection: Selection, *, write=False, command=False):
    # ponytail: one lock serializes file mutations and mode changes; use admission
    # leases if long file operations make management latency significant.
    from .config import hold_workspace_config

    with hold_workspace_config() as state:
        with _LOCK:
            _require_locked(selection, state, write=write)
            # 整个文件操作期间持配置锁：workspace 工具读到的根与检查时一致。
            yield


def status() -> dict:
    from .windows_sandbox import backend_status
    selected = snapshot()
    backend = backend_status()
    return {'mode': selected.mode, 'workspace': selected.workspace,
            'generation': selected.generation, **backend,
            'command_backend': 'current-windows-account',
            'file_boundary': 'controlled-workspace-tools',
            'os_sandbox': False,
            'sandbox_enforcement': 'none',
            'restart_mode': selected.mode}

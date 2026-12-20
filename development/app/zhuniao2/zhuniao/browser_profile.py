"""本地浏览器的实例身份、交接与整次调用的串行准入。导入时不访问磁盘或浏览器。"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from .paths import get_paths


class BrowserError(RuntimeError):
    """面向调用方的简短状态错误，不携带命令行、端口或页面内容。"""


_TAB = 'zb:'
_BROWSER_PATH = r'/devtools/browser/[A-Za-z0-9_-]{1,128}'
_NOTES = {
    'external': '使用已配置的外部 CDP，未探测连接。',
    'stopped': '专属资料保留在本机。',
    'bird': '竹鸟可以使用专属浏览器。',
    'handoff': '正在交接，请等待在途操作结束。',
    'user': '用户已接管，竹鸟暂停操作。',
    'unknown': '尚未确认专属实例，请重新核验。',
}


@dataclass
class _Instance:
    pid: int
    marker: str
    port: int = 0
    path: str = ''
    launcher: bool = False

    def __post_init__(self):
        if (type(self.pid) is not int or not 0 < self.pid < 2**32
                or not re.fullmatch('[0-9a-f]{32}', self.marker)
                or type(self.port) is not int or not 0 <= self.port <= 65535 or type(self.launcher) is not bool
                or not (re.fullmatch(_BROWSER_PATH, self.path) if self.port else self.path == '')):
            raise BrowserError('专属实例记录无效。')


@dataclass(frozen=True)
class Lease:
    generation: str
    endpoint: str | None
    downloads: Path | None
    _seen: set[str]
    _documents: dict[str, tuple]

    def remember(self, raw_id: str, document: tuple):
        if self.endpoint is not None:
            self._documents[raw_id] = document

    def check_document(self, raw_id: str, document: tuple):
        if self.endpoint is not None and (raw_id not in self._documents or self._documents[raw_id] != document):
            self._documents.pop(raw_id, None)
            self._seen.discard(raw_id)
            raise BrowserError('页面已变化，请重新读取。')

    def encode(self, raw_id: str, observed: bool = False) -> str:
        if self.endpoint is None:
            return raw_id
        if observed:
            self._seen.add(raw_id)
        return f'{_TAB}{self.generation}:{raw_id}'

    def decode(self, tab_id: str, require_seen: bool = False) -> str:
        if not isinstance(tab_id, str) or not tab_id:
            raise BrowserError('请选择页面。')
        if self.endpoint is None and not tab_id.startswith(_TAB):
            return tab_id
        prefix = f'{_TAB}{self.generation}:'
        if self.endpoint is None or not tab_id.startswith(prefix) or len(tab_id) == len(prefix):
            raise BrowserError('页面编号已失效，请重新获取。')
        raw = tab_id[len(prefix):]
        if require_seen and raw not in self._seen:
            raise BrowserError('请先重新查看这个页面。')
        return raw


def _executable() -> Path:
    for product in ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'):
        for key in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            folder = os.environ.get(key)
            if folder and (path := Path(folder) / product).is_absolute() and path.is_file():
                return path
    raise BrowserError('未找到本机 Chrome 或 Edge。')


def _pid_exited(pid: int) -> bool:
    """重启后没有 Popen，仅查询存活性；永不凭 PID 操作或终止进程。"""
    import _winapi

    try:
        handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    except OSError as exc:
        if exc.winerror == 87:  # ERROR_INVALID_PARAMETER: PID 已不存在
            return True
        raise
    try:
        return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
    finally:
        _winapi.CloseHandle(handle)


def _no_links(*paths: Path) -> None:
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
            raise BrowserError('专属浏览器目录或状态文件不能是链接。')


class Manager:
    def __init__(self):
        self._cv = threading.Condition()
        self._admit = True
        self._busy = self._changing = self._user = self._invalid = False
        self._restore_downloads = False
        self._mode = self._phase = 'external'
        self._root: Path | None = None
        self._instance: _Instance | None = None
        self._process: subprocess.Popen | None = None
        self._advance()

    def _advance(self):
        self._generation = uuid4().hex
        self._seen = set()
        self._documents = {}

    def _load(self):
        if self._root is not None:
            return
        self._root = get_paths().browser_dir
        self._state = self._root / 'state.json'
        self._profile = self._root / 'user-data'
        self._downloads = self._root / 'downloads'
        self._active = self._profile / 'DevToolsActivePort'
        try:
            _no_links(self._root.parent, self._root, self._state)
            if not self._state.exists():
                return
            saved = json.loads(self._state.read_text(encoding='utf-8'))
            mode, user, instance = saved['mode'], saved['user'], saved['instance']
            if (mode not in ('external', 'dedicated') or type(user) is not bool
                    or mode == 'external' and instance is not None or user and instance is None):
                raise ValueError
            self._mode, self._user = mode, user
            if instance is not None:
                self._instance = _Instance(**instance)
                self._phase = 'unknown'  # 旧记录不是接管证明，也不恢复已观察编号
            elif mode == 'dedicated':
                self._phase = 'stopped'
        except (OSError, KeyError, ValueError, TypeError, BrowserError):
            self._invalid = True
            self._mode, self._phase = 'dedicated', 'unknown'

    def _save(self, *, mode=None, user=None):
        from .tools.workspace import _atomic_write

        _no_links(self._root.parent, self._root, self._state)
        self._root.mkdir(parents=True, exist_ok=True)
        saved = dict(mode=self._mode if mode is None else mode,
                     user=self._user if user is None else user,
                     instance=asdict(self._instance) if self._instance else None)
        _atomic_write(self._state, json.dumps(saved).encode(), exclusive=False)
        self._mode, self._user = saved['mode'], saved['user']

    def _exited(self):
        if self._instance.launcher:
            return False  # 启动器退出并不证明浏览器退出，不能据此换实例或报告 clean。
        if self._process is not None:
            return self._process.poll() is not None
        return _pid_exited(self._instance.pid)

    def _forget(self):
        self._process = self._instance = None
        self._user = False
        self._save()

    def _launch(self):
        _no_links(self._root.parent, self._root, self._profile, self._downloads, self._active)
        for folder in (self._profile, self._downloads):
            folder.mkdir(exist_ok=True)
        old = self._active.read_bytes() if self._active.exists() else None
        marker = uuid4().hex
        args = [str(_executable()), '--headless=new', '--enable-automation',
                '--no-first-run', '--no-default-browser-check', '--disable-background-mode',
                '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
                '--window-size=1280,800', '--force-device-scale-factor=1',
                f'--user-data-dir={self._profile}', f'--zb-instance={marker}', 'about:blank']
        self._process = subprocess.Popen(args, shell=False, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self._instance = _Instance(self._process.pid, marker)
        self._save()
        deadline = time.monotonic() + 10
        # Edge 的启动器可能先正常退出，再由专属浏览器写入新端口。
        while time.monotonic() < deadline and self._process.poll() in (None, 0):
            _no_links(self._active)
            if self._active.exists():
                data = self._active.read_bytes()
                if data != old and b'\n/devtools/browser/' in data:
                    launcher = self._process.poll() == 0
                    self._instance = replace(self._read_port(data), launcher=launcher)
                    self._save()
                    if launcher:
                        self._verify(launcher=True)
                    # 调用方仍须对最终 PID 重新执行普通 _verify，随后才能操作。
                    return
            time.sleep(0.05)
        raise BrowserError('未确认专属浏览器启动。')

    def _read_port(self, data: bytes):
        port, path = data.decode('ascii').splitlines()
        if not re.fullmatch('[0-9]{1,5}', port) or not 0 < int(port) <= 65535:
            raise BrowserError('专属浏览器端口无效。')
        return replace(self._instance, port=int(port), path=path)

    def _verify(self, *, configure=False, close=False, launcher=False):
        """每次入场核对本地文件、发现接口、命令行和浏览器 PID；关停用同一条连接。"""
        from websockets.exceptions import ConnectionClosed

        from .tools import browser

        _no_links(self._root.parent, self._root, self._profile, self._downloads, self._active)
        current = self._instance
        if current.launcher != launcher:
            raise BrowserError('未确认专属浏览器进程。')
        if self._exited() or self._process is not None and self._process.pid != current.pid:
            raise BrowserError('专属浏览器已退出。')
        if self._read_port(self._active.read_bytes()) != current:
            raise BrowserError('专属浏览器身份不符。')
        endpoint = f'http://127.0.0.1:{current.port}'
        raw = browser._get(endpoint, '/json/version')['webSocketDebuggerUrl']
        if browser._ws(endpoint, raw, 'browser') != f'ws://127.0.0.1:{current.port}{current.path}':
            raise BrowserError('专属浏览器身份不符。')
        with browser._connection(endpoint, raw, 'browser', []) as cdp:
            args = cdp.call('Browser.getBrowserCommandLine')['arguments']
            processes = cdp.call('SystemInfo.getProcessInfo')['processInfo']
            pids = [p['id'] for p in processes if p['type'] == 'browser']
            if ('--enable-automation' not in args
                    or [s for s in args if s.startswith('--user-data-dir=')] != [f'--user-data-dir={self._profile}']
                    or [s for s in args if s.startswith('--zb-instance=')] != [f'--zb-instance={current.marker}']
                    or len(pids) != 1 or type(pids[0]) is not int):
                raise BrowserError('专属浏览器身份不符。')
            if launcher:
                # 仅本次新文件允许一次从退出码 0 的启动器转交，新 PID 不从旧记录推断。
                child = replace(current, pid=pids[0], launcher=False)
                if self._process.poll() != 0 or child.pid == current.pid or _pid_exited(child.pid):
                    raise BrowserError('未确认专属浏览器进程。')
                self._process = None
                self._instance = child
                self._save()
                return
            if pids[0] != current.pid or self._exited():
                raise BrowserError('专属浏览器身份不符。')
            if close:
                try:
                    cdp.call('Browser.close', mutate=True)
                except (ConnectionError, ConnectionClosed):
                    pass  # 进程可能先于 WebSocket 回执退出；调用方仍须确认进程退出。
            elif configure:
                cdp.call('Browser.setDownloadBehavior', {
                    'behavior': 'allow', 'downloadPath': str(self._downloads)}, mutate=True)
                self._restore_downloads = False
        return endpoint

    def _stop(self, deadline):
        if self._instance is None:
            return
        if not self._exited():
            if time.monotonic() >= deadline:
                raise BrowserError('专属浏览器关停待确认。')
            try:
                self._verify(close=True)
            except Exception:
                if not self._exited():
                    raise
            while not self._exited():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise BrowserError('专属浏览器关停待确认。')
                time.sleep(min(left, 0.05))
        self._forget()

    def _refresh(self):
        self._load()
        if self._busy or self._changing or self._instance is None:
            return
        try:
            if self._exited():
                self._forget()
                self._phase = 'stopped'
                self._advance()
        except Exception:
            self._phase = 'unknown'
            self._advance()

    def status(self) -> dict:
        with self._cv:
            self._refresh()
            phase = 'handoff' if self._changing else self._phase
            return dict(mode=self._mode, phase=phase, generation=self._generation,
                        busy=self._busy or self._changing, note=_NOTES[phase])

    def _check(self, generation):
        if not self._admit:
            raise BrowserError('服务正在停止。')
        if self._invalid:
            raise BrowserError('专属浏览器记录不可用。')
        if self._changing or generation != self._generation:
            raise BrowserError('浏览器状态已变化，请刷新。')

    def _settle(self, phase):
        self._phase = phase
        self._busy = self._changing = False
        self._cv.notify_all()

    def _unconfirmed(self):
        if self._instance is not None:
            return 'unknown'
        return 'external' if self._mode == 'external' else 'stopped'

    def control(self, action: str, generation: str) -> dict:
        with self._cv:
            self._refresh()
            self._check(generation)
            allowed = {
                'external': ('dedicated',), 'stopped': ('start', 'external'),
                'bird': ('take', 'stop'), 'user': ('give', 'stop'),
                'unknown': ('start', 'stop'),
            }
            if (action not in allowed[self._phase]
                    or self._busy and self._phase in ('stopped', 'unknown')):
                raise BrowserError('当前状态不能执行此操作。')
            # 在等待持有者之前撤销排队请求；不占着条件锁做同步 CDP I/O。
            self._changing = True
            self._advance()
            self._cv.notify_all()
            while self._busy:
                self._cv.wait()
            self._busy = True
        try:
            if action in ('dedicated', 'external'):
                self._save(mode=action)
                phase = 'stopped' if action == 'dedicated' else 'external'
            elif action == 'stop':
                self._stop(time.monotonic() + 10)
                phase = 'stopped'
            else:
                if action == 'take':
                    self._save(user=True)
                if self._instance is None:
                    self._launch()
                self._verify(configure=action == 'start' or self._restore_downloads)
                if action == 'give':
                    self._save(user=False)
                phase = 'user' if self._user else 'bird'
        except Exception as exc:
            with self._cv:
                self._settle(self._unconfirmed())
            if isinstance(exc, BrowserError):
                raise
            raise BrowserError('未确认专属浏览器状态，请重新核验。') from None
        with self._cv:
            self._settle(phase)
            return self.status()

    @contextmanager
    def operation(self, user=False, generation=None):
        with self._cv:
            self._refresh()
            if generation is None and not user:
                generation = self._generation  # 在排队前取代次，每次醒来都核对
            while True:
                self._check(generation)
                if user and self._phase != 'user' or not user and self._user:
                    raise BrowserError('当前浏览器操作权不符。')
                if not self._busy:
                    break
                self._cv.wait()
            self._busy = True
        try:
            endpoint = downloads = None
            reconnect = False
            if self._mode == 'dedicated':
                reconnect = self._phase in ('stopped', 'unknown')
                try:
                    if not self._instance:
                        self._launch()
                    endpoint = self._verify(configure=reconnect or self._restore_downloads)
                    downloads = self._downloads
                except Exception:
                    with self._cv:
                        self._phase = self._unconfirmed()
                        self._advance()
                    raise BrowserError('未确认专属浏览器身份，请重新核验。') from None
            with self._cv:
                self._check(generation)
                if reconnect:
                    self._phase = 'bird'
                    self._advance()
                lease = Lease(self._generation, endpoint, downloads, self._seen, self._documents)
            try:
                yield lease
            except (BrowserError, ValueError):
                raise
            except Exception:
                if endpoint:
                    with self._cv:
                        # 下载暂存路径可能尚未复原。保留接管者，下一次入场先核验并恢复。
                        self._restore_downloads = True
                        self._advance()
                raise
        finally:
            with self._cv:
                self._busy = False
                self._cv.notify_all()

    def open_admission(self):
        with self._cv:
            self._admit = True

    def close_admission(self):
        with self._cv:
            self._admit = False
            self._cv.notify_all()

    def shutdown(self, deadline: float) -> dict:
        self.close_admission()
        with self._cv:
            while self._busy or self._changing:
                left = deadline - time.monotonic()
                if left <= 0:
                    return dict(ok=False, clean=False)
                self._cv.wait(left)
            self._load()
            if self._invalid:
                return dict(ok=False, clean=False)
            self._busy = True
        try:
            self._stop(deadline)
        except Exception:
            with self._cv:
                self._advance()
                self._settle('unknown')
            return dict(ok=False, clean=False)
        with self._cv:
            self._advance()
            self._settle('external' if self._mode == 'external' else 'stopped')
        return dict(ok=True, clean=True)


manager = Manager()

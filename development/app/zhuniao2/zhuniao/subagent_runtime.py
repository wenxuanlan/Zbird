"""子代理后台运行时（进程内）：真实线程、FIFO 补问、独立停止、宿主通知。

这里只放「活」的东西：后台线程、停止事件、待处理补问、待投递通知。持久事实
（状态、结论、会话存档）仍在插件 meta 表与 jobs/tasks 表里，这里不复制第二份，
所以重启后不会因为这里丢了内存就重跑旧分身。

规矩：
- 不建事件循环、不碰 QQ/凭证/外发；后台线程是原生线程，上下文干净（Python 3.12
  线程默认空 context，不继承 QQ 的 ContextVar）。
- 通知只在宿主事件循环里用 call_soon_threadsafe 唤醒；宿主没绑定时通知保留，
  等下一次绑定再投递（不丢）。
- 单 jid 一把锁：收件（FIFO 追加）与结算（出队、删线程）在同一把锁里，竞态不丢消息。
- 停止用独立 Event，不 cancel 共享 parent budget；真实线程没停就仍是 live。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

log = logging.getLogger(__name__)



class _Job:
    """一个 jid 的后台线程与它的补问队列。"""

    __slots__ = ('jid', 'worker', 'thread', 'inbox', 'stop', 'stopping')

    def __init__(self, jid: str, worker: Callable[..., Any]) -> None:
        self.jid = jid
        self.worker = worker
        self.thread: threading.Thread | None = None
        self.inbox: list[dict[str, Any]] = []
        self.stop = threading.Event()
        self.stopping = False


class Host:
    """宿主事件循环的唤醒入口。只认当前绑定的这一个。"""

    __slots__ = ('loop', 'wake')

    def __init__(self, loop: Any, wake: Callable[[], Any]) -> None:
        self.loop = loop
        self.wake = wake


_lock = threading.Lock()
_jobs: dict[str, _Job] = {}
# Instance-local bindings survive plugin reload, never a runtime reset.
_subagent_bindings: dict[str, Any] = {}
_notices: list[dict[str, Any]] = []
_seen: dict[tuple[str, int], None] = {}
_host: Host | None = None
_accepting = True


def accepting() -> bool:
    """宿主还收不收新分身。没绑定宿主（进程启动/已关闭）时 False。"""

    return _accepting


def live(jid: str) -> str | None:
    """这个 jid 在本进程的真实线程状态：running / stopping / None。"""

    with _lock:
        job = _jobs.get(jid)
        if job is None:
            return None
        return 'stopping' if job.stopping else 'running'


def live_count() -> int:
    with _lock:
        return len(_jobs)


def bind_host(loop: Any, wake: Callable[[], Any]) -> Host:
    """宿主启动时绑定。重复绑定是换代：旧 Host 对象自然失效。"""

    global _host, _accepting
    host = Host(loop, wake)
    with _lock:
        if _host is None and not _accepting and not _jobs:
            # After a clean service generation ended, no principal may recover these bindings.
            _subagent_bindings.clear()
        _host = host
        _accepting = True
        pending = bool(_notices)
    if pending:
        _wake(host)
    return host


def close_host(host: Host | None) -> dict[str, Any]:
    """宿主关闭：关新入场、给所有 live 线程停信号、丢待投递通知。

    只发信号不 join：真实线程还活着，看板必须仍显示 stopping，不能假 clean。
    """

    global _host, _accepting
    with _lock:
        if host is not None and host is not _host:
            return dict(closed=False, dropped=0, stopping=0)
        _host = None
        _accepting = False
        dropped = list(_notices)
        _notices.clear()
        jobs = list(_jobs.values())
        for job in jobs:
            job.stopping = True
            job.inbox.clear()
            job.stop.set()
    for notice in dropped:  # 宿主已关：逐条记固定原因，不无声丢回执
        reject(notice, 'host_closed')
    return dict(closed=True, dropped=len(dropped), stopping=len(jobs))


def submit(jid: str, worker: Callable[..., Any], item: dict[str, Any], *, prepare=None) -> str:
    """给一个还没有线程的 jid 起后台线程。返回 started / live / closed。"""

    with _lock:
        if not _accepting:
            return 'closed'
        if jid in _jobs:
            job = _jobs[jid]
            if job.stopping:
                return 'stopping'
            job.inbox.append(item)
            return 'queued'
        if prepare is not None and not prepare():
            return 'conflict'
        job = _Job(jid, worker)
        _jobs[jid] = job
        thread = threading.Thread(target=_run, args=(job, item),
                                  name=f'zb-subagent-{jid[:10]}', daemon=True)
        job.thread = thread
    try:
        thread.start()
    except BaseException:  # noqa: BLE001 - 起不来就如实报失败，让调用方落 error，不静默
        with _lock:
            _jobs.pop(jid, None)
        log.exception('子代理后台线程启动失败（%s）', jid)
        return 'failed'
    return 'started'


def enqueue(jid: str, item: dict[str, Any]) -> str:
    """运行中补问进 FIFO，由当前线程在本轮工具边界后取走。返回 queued / idle / stopping。"""

    with _lock:
        job = _jobs.get(jid)
        if job is None:
            return 'idle'
        if job.stopping or not _accepting:
            return 'stopping'
        job.inbox.append(item)
        return 'queued'


def request_stop(jid: str) -> tuple[str, int]:
    """请求停止：关入场、丢排队补问、给线程停信号。返回 (状态, 丢弃的补问数)。"""

    with _lock:
        job = _jobs.get(jid)
        if job is None:
            return 'idle', 0
        job.stopping = True
        dropped = len(job.inbox)
        job.inbox.clear()
        job.stop.set()
        return 'stopping', dropped


def drain(jid: str) -> list[str]:
    """工具边界一次取走运行中补问的 FIFO；没有 live 线程时返回空（消息已在 enqueue 时分流）。"""

    with _lock:
        job = _jobs.get(jid)
        if job is None:
            return []
        texts = [str(item.get('text') or '') for item in job.inbox]
        job.inbox.clear()
    return [text for text in texts if text]


def notify(notice: dict[str, Any]) -> bool:
    """入队一条内部回执（jid + 版本去重）并唤醒宿主。宿主没绑定就留着，不丢。"""

    key = (str(notice.get('jid') or ''), int(notice.get('version') or 0))
    with _lock:
        if key in _seen:
            return False
        _seen[key] = None
        closed = not _accepting
        if not closed:
            _notices.append(notice)
        host = _host
    if closed:
        reject(notice, 'host_closed')
        return False
    _wake(host)
    return True


def take_notice(host: Host | None) -> dict[str, Any] | None:
    """宿主在自己的事件循环里取一条待投递回执；不是当前宿主一律取不到。"""

    with _lock:
        if host is None or host is not _host or not _notices:
            return None
        return _notices.pop(0)


def pending_notices() -> int:
    with _lock:
        return len(_notices)


def reject(notice: dict[str, Any], reason: str) -> None:
    """宿主投递不了：记固定原因，不进队列、不无限重试，不无声吞掉。"""

    notice['delivery_reason'] = reason
    log.warning('子代理回执未投递（%s v%s）：%s',
                notice.get('jid'), notice.get('version'), reason)
    record_receipt(notice, reason=reason)


def record_receipt(notice: dict[str, Any], *, text: str = '', reason: str = '') -> bool:
    """内部回执独立于任务验收；同版本落库，不外发、不冒充已核验。"""
    import json
    from . import db
    from .textutil import now_ms

    jid, version = str(notice.get('jid') or ''), notice.get('version', 0)
    value = json.dumps(dict(jid=jid, version=version, text=text[:8000], reason=reason,
                            verification='unverified'), ensure_ascii=False)
    try:
        db.run_affected(
            'INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms',
            (f'subagent_receipt:{jid}:{version}', value, now_ms()))
        return True
    except Exception:
        notice['delivery_reason'] = 'receipt_store_failed'
        log.exception('子代理内部回执保存失败（%s v%s）', jid, version)
        return False


def _wake(host: Host | None) -> None:
    if host is None:
        return
    try:
        host.loop.call_soon_threadsafe(host.wake)
    except (RuntimeError, AttributeError):
        # 宿主事件循环已关：通知留在队列里，等下一次绑定再投递。
        pass


def _run(job: _Job, item: dict[str, Any]) -> None:
    """后台线程主循环：一轮结算完才取队列里的下一条；停止信号到了就退出。

    取「下一条 / 退出」和收件在同一把锁里一次做完：结算与收件竞态不能丢消息——
    一旦这里退出，enqueue 只会看到 idle（转成空闲续接），不会把消息塞进死线程。
    """

    try:
        while True:
            try:
                job.worker(job, item)
            except BaseException:  # noqa: BLE001 - 线程不能静默死掉，也不能吞掉下一轮
                log.exception('子代理后台线程一轮失败（%s）', job.jid)
            with _lock:
                if job.stopping or not job.inbox:
                    if _jobs.get(job.jid) is job:
                        _jobs.pop(job.jid, None)
                    return
                previous_token = item.get('run_token')
                item = job.inbox.pop(0)
                item['previous_token'] = previous_token
    except BaseException:
        with _lock:
            if _jobs.get(job.jid) is job:
                _jobs.pop(job.jid, None)
        raise


def reset() -> None:
    """测试专用：清掉本进程的线程表/通知/宿主，不写持久状态。"""

    global _host, _accepting
    with _lock:
        if _jobs:
            raise RuntimeError('cannot reset while subagent threads are registered')
        _notices.clear()
        _seen.clear()
        _subagent_bindings.clear()
        _host = None
        _accepting = True

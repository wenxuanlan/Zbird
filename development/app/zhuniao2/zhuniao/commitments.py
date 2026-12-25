"""关联明确的反馈动作和已呈现的机会；不调度、不代发、不保留正文。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from . import autonomy_state, db, execution, observations
from .textutil import now_ms


_PRESENTED = ContextVar("presented_intention", default=None)
_SENDING = ContextVar("sending_commitment", default=None)


@dataclass
class _Binding:
    page: object
    context: execution.ExecutionContext
    event_id: str = ""
    where: str = ""
    active: bool = True


@contextmanager
def _bind(variable, link):
    token = variable.set(link)
    try:
        yield
    finally:
        # reset 只影响当前上下文；复制出去的旧绑定也必须失效。
        link.active = False
        variable.reset(token)


def presenting(page, context):
    """仅本次主决策可用；决定和关联发送各自检查权限。"""
    return _bind(_PRESENTED, _Binding(page, context))


def current_page():
    link = _PRESENTED.get()
    ctx = execution.current()
    if link and link.active and ctx is not None and link.context is ctx and ctx.main_decision:
        return link.page
    return None


def reserve(page, event_id, where) -> str:
    """返回空串才可继续。按实际呈现版本原子核对、占位，网络提交不持有锁。"""
    return _check(page, event_id, where, claim=True)


def sending(page, event_id, where):
    """只绑定已预占的这一次发送，覆盖润色、引用和所有拆段。"""
    return _bind(_SENDING, _Binding(page, execution.current(), event_id, where))


def preflight(where) -> bool:
    """实际提交前逐段复核。无关联动作不查库；失效的绑定不能降级为普通发送。"""
    link = _SENDING.get()
    if link is None:
        return True
    if (not link.active or link.where != where or link.context is not execution.current()
            or current_page() is not link.page):
        return False
    try:
        reason = _check(link.page, link.event_id, where, claim=False)
        return not reason and link.active and current_page() is link.page
    except Exception:
        return False


def _check(page, event_id, where, *, claim):
    if (not page or not isinstance(event_id, str) or event_id not in page.ids
            or not page.settled or not page.submitted or not autonomy_state.intention_enabled()):
        return "请核对本次已见的约定编号。"
    allowed = observations.source_scope()
    with (db.tx() if claim else db.ro()) as conn:
        if not claim:
            conn.execute("BEGIN")
        # 已见事件固定在呈现时的版本；与现行意向按 id、revision 等值连接，改回同址也不续用。
        row = conn.execute("""
            SELECT json_extract(v.snapshot,'$.commitment.to') AS address, r.status AS report_status
            FROM intention_events e JOIN intentions i USING(id,revision)
            JOIN intention_versions v USING(id,revision)
            LEFT JOIN commitment_reports r ON r.event_id=e.event_id
            WHERE e.event_id=? AND e.batch_id=? AND e.request_id=?
              AND e.status='seen' AND i.state='active'
              AND e.event_id=(SELECT min(o.event_id) FROM intention_events o
                  WHERE o.batch_id=e.batch_id AND o.id=e.id AND o.revision=e.revision
                    AND o.occurrence_key=e.occurrence_key AND o.status='seen')
        """, (event_id, page.batch, page.request_id)).fetchone()
        if not row or not row["address"] or row["address"] != where:
            return "没有匹配的现行约定或约定地址不同，请先核对。"
        if event_id in observations.expired_events(conn, page.batch, page.request_id, allowed=allowed):
            return "这次观察依据已经失效。"
        if not claim:
            return "" if row["report_status"] == "sending" else "反馈占位已失效。"
        changed = conn.execute("""
            INSERT INTO commitment_reports(event_id,status,updated_ms) VALUES(?,'sending',?)
            ON CONFLICT(event_id) DO UPDATE SET status='sending',updated_ms=excluded.updated_ms
            WHERE commitment_reports.status='not_sent'
        """, (event_id, now_ms()))
        if changed.rowcount != 1:
            return "该次反馈已发送或结果未明，请核对，不要重发。"
    return ""


def finish(event_id, receipt):
    """仅明确未提交或被拒才允许后续主动重试；中断留在 sending。"""
    status = receipt.get("status")
    if receipt.get("ok") is True and status == "confirmed":
        outcome = "confirmed"
    elif receipt.get("emitted") or (receipt.get("payload") or {}).get("已确认段"):
        outcome = "partial"
    elif receipt.get("ok") is False and (status in ("blocked", "not_sent", "rejected")
            or receipt.get("error_code") == "chat_refresh_required"):
        outcome = "not_sent"
    else:
        outcome = "unknown"
    with db.tx() as conn:
        conn.execute("""UPDATE commitment_reports SET status=?, updated_ms=?
                        WHERE event_id=? AND status='sending'""", (outcome, now_ms(), event_id))

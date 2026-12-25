"""只给本次主请求装载仍有效的意向线索，不往工作历史追加正文。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from uuid import uuid4

from . import autonomy_state, db, intention_events as events, work_events
from .chat_windows import dumps, opened_records
from .textutil import norm_text, now_ms, truncate


def _window_batch(where, records):
    if not records:
        return ""
    users = {str(r["uid"]) for r in records}
    marks = ",".join("?" for _ in users)
    candidates = db.rows(f"""
        SELECT id,revision,condition_id,kind,spec FROM intention_conditions
        JOIN intentions USING(id,revision)
        WHERE state='active' AND (kind='context' OR
            (kind='person' AND json_extract(spec,'$.uid') IN ({marks})))""", tuple(users))
    # 同一收件行的多个条件共用一个发生键。匹配只看主动查阅后的显示文本，不取原始包。
    signals = [(r["id"], str(r["uid"]), norm_text(r.get("content"))) for r in records]
    matches = []
    for row in candidates:
        spec = json.loads(row["spec"])
        query = norm_text(spec.get("query"))
        for line, uid, text in signals:
            if (uid == spec.get("uid") if row["kind"] == "person" else query and query in text):
                matches.append((row, line))
    now = now_ms()
    if matches:
        with db.tx() as conn:
            for row, line in matches:
                events.record(conn, id=row["id"], revision=row["revision"],
                              condition_id=row["condition_id"], occurrence_key=f"inbox:{line}",
                              evidence_ref={"窗口行": line}, due_ms=now, scope=where)
    return events.claim_batch(now, scope=where)


def _pack(batch, rows, fits, *, current_keys=()):
    groups = {}
    for row in rows:
        fact = row["id"], row["revision"], row["occurrence_key"]
        groups.setdefault(fact, []).append(row)
    chosen, ids, message = [], [], None
    for group in groups.values():
        row = group[0]
        evidence = list(dict.fromkeys((r["kind"], r["evidence_ref"]) for r in group))
        card = {"id": row["id"], "revision": row["revision"],
                "摘要": truncate((row["title"] + " " + row["body"]).strip(), 180),
                "依据": [[kind, truncate(ref, 320)] for kind, ref in evidence]}
        if row["scope"] and row["scope"] != events.ROUTINE_SCOPE and row["occurrence_key"] not in current_keys:
            card["来源"] = "此前查阅时留下的线索，非本次命中"
        if row.get("terms"):
            # 同一事实的多个条件共用一张卡、一个可关联编号，不重复计成多份汇报。
            card.update(event_id=min(r["event_id"] for r in group), commitment=json.loads(row["terms"]))
        content = {"batch_id": batch, "条目": chosen + [card]}
        if any("commitment" in c for c in content["条目"]):
            content["约定说明"] = ("已见不是已发送。each 每次、changes 变化时；若决定反馈，用 send_message "
                                  "显式填约定地址 where 和本条 event_id。未约地址不猜。改约后旧编号失效。")
        if len(content["条目"]) < len(groups):
            content["还有待看"] = len(groups) - len(content["条目"])
        candidate = {"role": "user", "content":
                     "【自己的意向线索，非来信】是否行动由你自己决定。intentions 用 get 看全文，list 翻页。\n" + dumps(content)}
        if fits([candidate]):
            chosen.append(card)
            ids.extend(r["event_id"] for r in group)
            message = candidate
    if not message:
        return None
    cards = [{k: v for k, v in card.items() if k != "摘要"} for card in chosen]
    basis = "【本次意向依据，非新事件】\n" + dumps({"batch_id": batch, "条目": cards})
    return Page(batch, message, ids, message["content"], basis)


def prepare(batch, where, inbox_ids, text, request, fits):
    """窗口不发起额外请求；局部查询失败也不能中止原聊天。"""
    page = None
    try:
        from . import daily_impressions, execution, routines
        routine = bool(batch and daily_impressions.bound_batch(execution.current(), batch))
        if not (routines.enabled() if routine else autonomy_state.intention_enabled()):
            return None
        scope = events.ROUTINE_SCOPE if routine else ""
        current_keys = set()
        if not batch:
            if not any(m.get("role") == "user" and isinstance(m.get("content"), str)
                       and m["content"].endswith("\n" + text) for m in request):
                return None
            scope = where
            records = opened_records(where, inbox_ids, text)
            current_keys = {f"inbox:{r['id']}" for r in records}
            batch = _window_batch(where, records)
        if not batch:
            return None
        rows = [row for row in events.items(batch) if row["scope"] == scope]
        page = _pack(batch, rows, fits, current_keys=current_keys)
        if routine:
            # 不能把未呈现的主题也算入这一次共读。
            if not page or len(page.ids) != len(rows):
                page = None
                return None
            page.routine = True
        if page:
            request.append(page.message)
            return page
    except Exception:
        work_events.emit("intention_batch", status="prepare_failed")
    finally:
        if batch and not page:
            release(batch)
    return None


def release(batch):
    try:
        events.release(batch)
    except Exception:
        work_events.emit("intention_batch", status="release_failed", details={"batch_id": batch})


@dataclass
class Page:
    batch: str
    message: dict
    ids: list[str]
    expected: str
    basis: str
    request_id: str = field(default_factory=lambda: uuid4().hex)
    submitted: bool = False
    settled: bool = False
    usage_shown: bool = False
    known_input: int = 0
    routine: bool = False

    def enabled(self):
        if self.routine:
            from . import routines
            return routines.enabled()
        return autonomy_state.intention_enabled()

    def cost_note(self, bill):
        """只给本批次一次可忽略的检查点提示，不触发新请求或暂停。"""
        if self.usage_shown:
            return ""
        calls = bill.calls
        failing = len(calls) >= 3 and all(c.get("ok") is False for c in calls[-3:])
        if not failing and len(calls) < 10 and self.known_input < 300_000:
            return ""
        tokens = f"，已知输入 {self.known_input} tokens" if self.known_input else ""
        errors = "，最近三次未成功" if failing else ""
        return (f"【本批用量】{bill.rounds} 轮、{len(calls)} 次工具{tokens}{errors}。"
                "可以继续，也可留下进度、换方法或改天再看。")

    def begin(self, request):
        try:
            self.submitted = (self.enabled()
                              and self.message == {"role": "user", "content": self.expected}
                              and any(m is self.message for m in request)
                              and events.begin(self.batch, self.ids, self.request_id))
        except Exception:
            work_events.emit("intention_batch", status="begin_failed", details={"batch_id": self.batch})
        if not self.submitted:
            request[:] = [m for m in request if m is not self.message]
        return self.submitted

    def current(self):
        """已呈现的事实仍留在旧版，但迟到的动作不能凭旧条件启动。"""
        from . import observations
        with db.ro() as conn:
            conn.execute("BEGIN")
            active = conn.execute("""
                SELECT count(*) FROM intention_events JOIN intentions USING(id,revision)
                WHERE batch_id=? AND request_id=? AND status='seen' AND state='active'
            """, (self.batch, self.request_id)).fetchone()[0]
            return active == len(self.ids) and observations.events_current(conn, self.batch, self.request_id)

    def allows_followup(self, fits, extra):
        """只核验原来已交的整页；核验失败不影响普通聊天。"""
        try:
            return self.enabled() and self.current() and fits(extra)
        except Exception:
            return False

    def finish(self, status, context) -> bool:
        if self.settled:
            return False
        if not self.submitted:
            release(self.batch)
        else:
            try:
                events.finish(self.batch, status)
            except Exception:
                status = "settlement_failed"
                release(self.batch)
            work_events.emit("intention_batch", context=context, status=status, details={
                "batch_id": self.batch, "request_id": self.request_id, "event_ids": self.ids})
        self.settled = True
        return self.submitted and status == "seen"

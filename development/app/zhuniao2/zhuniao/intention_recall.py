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


def _pack(batch, rows, fits):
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
        content = {"batch_id": batch, "条目": chosen + [card]}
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
    cards = [{k: card[k] for k in ("id", "revision", "依据")} for card in chosen]
    basis = "【本次意向依据，非新事件】\n" + dumps({"batch_id": batch, "条目": cards})
    return Page(batch, message, ids, message["content"], basis)


def prepare(batch, where, inbox_ids, text, request, fits):
    """窗口不发起额外请求；局部查询失败也不能中止原聊天。"""
    page = None
    try:
        if not autonomy_state.intention_enabled():
            return None
        scope = ""
        if not batch:
            if not any(m.get("role") == "user" and isinstance(m.get("content"), str)
                       and m["content"].endswith("\n" + text) for m in request):
                return None
            scope = where
            batch = _window_batch(where, opened_records(where, inbox_ids, text))
        if not batch:
            return None
        rows = [row for row in events.items(batch) if row["scope"] == scope]
        page = _pack(batch, rows, fits)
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

    def begin(self, request):
        try:
            self.submitted = (autonomy_state.intention_enabled()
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
            return autonomy_state.intention_enabled() and self.current() and fits(extra)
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

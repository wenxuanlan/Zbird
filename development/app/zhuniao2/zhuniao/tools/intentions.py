"""查看、修订自己的意向，或对已呈现的批次记录处置。"""

from __future__ import annotations

import json

from .. import execution, intentions as store
from ..config import get_config
from ..textutil import truncate
from . import Param, TOOLS, register


def _receipt(row: dict) -> dict:
    return {key: row[key] for key in ("id", "revision", "state")}


def _status(row: dict, wake_enabled: bool) -> str:
    if row["state"] == "paused":
        return "已暂停"
    if row["state"] == "closed":
        return "已结束"
    if row.get("routine"):
        return "内置周期事务，按署理和每日整理开关调度"
    if not row["conditions"]:
        return "未设条件，可主动回看"
    return f"{len(row['conditions'])} 个条件" + ("" if wake_enabled else "，意向唤醒已关闭")


def _terms(row: dict) -> str:
    terms = row.get("commitment")
    if not terms:
        return ""
    rhythm = "每次反馈" if terms["report"] == "each" else "变化反馈"
    return f"（已约：{rhythm}，{terms['to'] or '未约地址'}）"


def _summary(row: dict) -> str:
    brief = " ".join((row["title"] + " " + row["body"]).split())
    label = "【内置周期事务】" if row.get("routine") else ""
    return f"{label}{row['id']} v{row['revision']} {row['state']}{_terms(row)}：{truncate(brief, 150)}"


def _list(state: str, cursor: str, limit: int) -> dict:
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("limit 请填 1–10 的整数。")
    page = store.listing(state=state, cursor=cursor, limit=limit)
    lines = [f"共 {page['total']} 条意向。以下为摘要，get 可读全文。"]
    from .observations import SPEC as watch_spec
    ctx = execution.current()
    unbound = (store.unbound_events() if ctx and TOOLS.get("observations") is watch_spec
               and ctx.permits(watch_spec) else set())
    for row in page["items"]:
        missing = (row["id"], row["revision"]) in unbound
        lines.append(_summary(row) + ("（有事件未登记观察）" if missing else ""))
    if page["next_cursor"]:
        lines.append(f"还有更多；保持筛选条件，list 续读 cursor={page['next_cursor']}")
    meta = {**page, "items": [_receipt(row) for row in page["items"]]}
    return {"ok": True, "text": "\n".join(lines), "payload": meta}


def _read(key: str, history: bool, offset: int, expected_revision: int | None) -> dict:
    if type(history) is not bool or type(offset) is not int or offset < 0:
        raise ValueError("history 请填布尔值，offset 请填非负整数。")
    row = store.get(key, history=history)
    if row is None:
        raise ValueError("没有这条意向。")
    if offset and (type(expected_revision) is not int or row["revision"] != expected_revision):
        raise ValueError("续读缺少原版本号或这条意向已变更，请从头重读。")
    # 历史已包含现版，不再重复一份正文。给主过程的 3600 字上限留出续读提示。
    data = json.dumps(row["history"] if history else row, ensure_ascii=False, separators=(",", ":"))
    if offset >= len(data):
        raise ValueError("offset 超出这条记录的范围，请从头重读。")
    end = min(offset + 3000, len(data))
    text = data[offset:end]
    if end < len(data):
        text += (f"\n尚未读完。继续 get：id={key}, history={str(history).lower()}, "
                 f"expected_revision={row['revision']}, offset={end}")
    meta = {**_receipt(row), "next_offset": end if end < len(data) else None}
    return {"ok": True, "text": text, "payload": meta}


@register(
    "intentions", "意向：记下想法和关注，按条件再想起。\n"
    "无条件可主动回看，不会自动到期；保存想法不等于接下委托任务。开启意向唤醒后，"
    "命中条件只提供线索。想定期查变化，还须给 event 登记观察。"
    '查方法：read_method {"name":"attention"}。',
    [
        Param("action", "string", "list 列摘要，get 读详情或历史，save 新建或修订，decide 可选记录本批决定。",
              required=True, enum=("list", "get", "save", "decide")),
        Param("state", "string", "list 可筛选 active、paused 或 closed。"),
        Param("cursor", "string", "list 续页用上次给出的游标。"),
        Param("limit", "int", "list 每页 1–10，默认 6。"),
        Param("id", "string", "get 或 decide 的意向编号；save 修订用 record.id。"),
        Param("batch_id", "string", "decide 在外层填 batch_id、id、expected_revision 和 choice。"),
        Param("choice", "string", "decide 仅记录决定；实际改期、结束用 save。",
              enum=("continue", "reschedule", "close", "none")),
        Param("history", "bool", "get 是否回看历次版本，默认否。"),
        Param("offset", "int", "get 续读位置，沿用上次的 history 和版本号。"),
        Param("expected_revision", "int", "外层版本号：save 新建填 0，修订、decide 和 get 续读填读到的 revision。"),
        Param("record", "object",
              "save 新建只需 body；修订填 record.id 和改动字段，expected_revision 放在 record 外。"
              "可选 title、reason、next_thought、"
              "state(active/paused/closed)、links:[{kind:person/task/memory/source/space,ref:字符串}]；source 可填工作区文件相对路径或其他出处。"
              "关联只记录你认为相关的来源，不自动决定完成或停更。"
              "conditions:[{kind,spec}]。time 的 spec.at 用带时区 ISO 时间；person 用 uid 字符串，"
              "context 用 query，event 用 key，absence 用 key 和 at。时间可加 interval_ms 周期。"
              "time 也可改用 repeat:daily/weekly/monthly/month_end 加 zone:IANA时区或 local，锚点仍填 at。内置整理只用一条日历重复条件，不绑定反馈约定。"
              "数组整组替换，原条件保留 condition_id。选择接下才加 commitment:{report:changes/each,to:明确地址或空串}；"
              "changes 变化反馈、each 每次反馈，省略保留，null 解除。不代你发送。"),
    ],
    scope="记忆",
)
def intentions(action: str, state: str = "", cursor: str = "", limit: int = 6, id: str = "",
               history: bool = False, offset: int = 0, expected_revision: int | None = None,
               record: dict | None = None, batch_id: str = "", choice: str = "") -> dict:
    try:
        if action == "list":
            return _list(state, cursor, limit)
        if action == "get":
            return _read(id, history, offset, expected_revision)
        if action == "decide":
            from .. import commitments, intention_events
            if (type(expected_revision) is not int or not isinstance(batch_id, str)
                    or not batch_id or not isinstance(id, str) or not id):
                raise ValueError("请给出本批的 batch_id、id 和 expected_revision。")
            page = commitments.current_page()
            if (not page or page.batch != batch_id or not page.submitted or not page.settled
                    or not page.request_id or not intention_events.disposition(
                        batch_id, id, expected_revision, choice, request_id=page.request_id, event_ids=page.ids)):
                raise ValueError("这批中没有对应的已见未处置项。")
            return {"ok": True, "text": f"已记录本次决定：{choice}。意向本身未改。"}
        if action != "save":
            raise ValueError("action 请用 list、get、save 或 decide。")
        if id or not isinstance(record, dict):
            raise ValueError("save 请提供 record；修订的 id 也填在 record 内。")
        context = execution.current()
        if context is None:
            raise ValueError("缺少执行来源，未写入。")
        wake_enabled = get_config().get("intention_wake_enabled")
        saved = store.save(record, expected_revision=expected_revision,
                           source=f"model:{context.actor}@{context.where_key}")
        if saved.get("conflict"):
            current = saved["current"]
            return {"ok": False, "error_code": "revision_conflict",
                    "text": f"意向已被修改，请用 get 重读后再编辑。当前摘要：{_summary(current)}",
                    "payload": {"current": _receipt(current)}}
        status = _status(saved, wake_enabled) + _terms(saved)
        if any(c["kind"] == "event" for c in saved["conditions"]):
            status += "。事件名本身不会取数，观察登记情况可用 observations 的 list 加 id 核对"
        return {"ok": True, "text": f"意向已保存：{saved['id']} v{saved['revision']} {saved['state']}。{status}。",
                "payload": _receipt(saved)}
    except ValueError as exc:
        return {"ok": False, "text": str(exc)}


SPEC = TOOLS["intentions"]

"""竹鸟维护联想词；来源只记录位置，不经本工具读取正文。"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from .. import associations
from . import Param, register

_OMITTED = object()


def _summary(row):
    label = f"{row['id']} v{row['revision']} {row['kind']}：{row['term']}"
    if row["aliases"]:
        label += "；别名：" + "、".join(row["aliases"])
    return label


def _directory(items, next_cursor=None, *, search=False):
    # 主过程只展示前 3600 字。游标不能越过没展示的词条，即使 limit 很大。
    shown, lines = [], []
    size = 0
    for item in items:
        line = _summary(item)
        if shown and size + len(line) > 3200:
            next_cursor = shown[-1]["id"]
            break
        shown.append(item)
        lines.append(line)
        size += len(line) + 1
    heading = "主词或别名完整匹配" if search else "按 id 升序，本页"
    lines.insert(0, f"{heading} {len(shown)} 条。get 可核对详情及版本。")
    if next_cursor is not None:
        lines.append(f"尚有更多，scan 续读 cursor={next_cursor}")
    return {"ok": True, "text": "\n".join(lines), "payload": {"items": shown, "next_cursor": next_cursor}}


def _detail(row):
    text = _summary(row) + "\n解释：" + row["explanation"]
    if row["recall_query"]:
        text += "\n检索词：" + row["recall_query"]
    if row["source_path"]:
        text += "\n已关联本机来源，未读取原文；完整修订时注意保留来源和锚点。"
    if len(text) > 3500:
        text = text[:3500] + "…（内容未完整展示，请勿据此覆盖。）"
    return text


@register(
    "association_words",
    "维护术语联想和记忆检索索引：list 看最近更新，scan 按稳定 id 升序翻页，search 按主词或别名查重。"
    "查重不占位，是否写入由你决定。get 查看一条，save 新建或整条修订，delete 只删一条。"
    "kind=glossary/source_link 是术语或文件入口；kind=memory_index 是人物、经历、知识等记忆检索线索，可不填来源文件。"
    "memory_index 可填写 recall_query，命中时只给你一条临时线索，由你自己决定是否调用 recall_memory。"
    "保存时提供主词、别名、简短解释；有原文时再提供本机普通文件绝对路径和行/页/时间锚点。"
    "路径仅作来源锚点；本工具不扫描目录、不读取原文、不调用 embedding。"
    "来源原文由主人在上下文查看页主动点开后按记录 id 查看。修改或删除必须先 get 并使用回执里的 revision。",
    [
        Param("action", "string", "list/scan/search/get/save/delete", required=True,
              enum=("list", "scan", "search", "get", "save", "delete")),
        Param("cursor", "string", "scan 首次省略，续页用 next_cursor，末页为 null。list 显式传 cursor 等同 scan。"),
        Param("query", "string", "search 必填一个完整主词或别名（≤120 字，忽略大小写，不查解释）。"),
        Param("kind", "string", "glossary 术语、memory_index 记忆索引、source_link 原文入口。", default="glossary",
              enum=("glossary", "memory_index", "source_link")),
        Param("id", "string", "get、修订或删除时使用的稳定联想词 id。"),
        Param("expected_revision", "int", "save/delete 的版本号；新建 save 用 0。"),
        Param("term", "string", "save 主词（≤120 字）。"),
        Param("aliases", "array", "save 别名数组，最多 20 个；匹配时按字面比较。"),
        Param("explanation", "string", "save 给主人和模型看的简短解释（≤1600 字）。"),
        Param("recall_query", "string", "memory_index 可选的 recall_memory 检索词；不自动执行。"),
        Param("source_path", "string", "save 来源文件的本机绝对路径；memory_index 可留空，只作为锚点，不读取正文。"),
        Param("anchor", "string", "可选行号、页码、时间段等定位说明（≤300 字）。"),
        Param("limit", "int", "list/scan 条数上限（1..500，默认 100），scan 也受回执长度限制。", default=100),
    ],
    scope="记忆",
)
def association_words(
    action: str = "", id: str = "", expected_revision: Any = 0, kind: str = "glossary", term: str = "",
    aliases: Sequence[str] = (), explanation: str = "", recall_query: str = "", source_path: str = "",
    anchor: str = "", limit: Any = 100, cursor: Any = _OMITTED, query: str = "",
) -> dict[str, Any]:
    try:
        act = str(action or "").strip()
        if act == "scan" or (act == "list" and cursor is not _OMITTED):
            page = associations.scan_records(cursor="" if cursor is _OMITTED else cursor, limit=limit)
            return _directory(**page)
        if act == "search":
            return _directory(associations.search_records(query), search=True)
        if act == "list":
            count = 100 if limit in (None, "") else limit
            items = associations.list_records(count)
            return {"ok": True, "text": f"最近更新的联想词 {len(items)} 条。按 id 翻页用 scan，查重用 search。",
                    "payload": {"items": items}}
        if act == "get":
            row = associations.get_record(id)
            if row is None:
                raise associations.NotFound("没有这条联想词。")
            return {"ok": True, "text": _detail(row), "payload": row}
        if act == "save":
            row = associations.save_record(
                kind=kind, term=term, aliases=aliases, explanation=explanation, recall_query=recall_query,
                source_path=source_path,
                anchor=anchor, record_id=id, expected_revision=expected_revision,
            )
            return {"ok": True, "text": f"已保存联想词「{row['term']}」{row['id']} v{row['revision']}。", "payload": row}
        if act == "delete":
            if not associations.delete_record(id, expected_revision):
                raise associations.NotFound("没有这条联想词。")
            return {"ok": True, "text": f"已删除联想词 {id}。", "payload": {"id": id}}
        raise associations.AssociationError("action 只能是 list、scan、search、get、save 或 delete。")
    except associations.Conflict as exc:
        return {"ok": False, "error_code": "revision_conflict", "text": str(exc), "payload": None}
    except associations.AssociationError as exc:
        return {"ok": False, "text": str(exc), "payload": None}
    except (OSError, sqlite3.Error) as exc:
        return {"ok": False, "text": f"联想词存储失败（{type(exc).__name__}）。", "payload": None}

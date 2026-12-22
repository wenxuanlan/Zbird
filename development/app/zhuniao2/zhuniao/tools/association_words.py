"""竹鸟维护联想词；来源只记录位置，不经本工具读取正文。"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from .. import associations
from . import Param, register


@register(
    "association_words",
    "维护术语联想和记忆检索索引：list 查看目录，get 查看一条，save 新建或按版本修订，delete 删除。"
    "kind=glossary/source_link 是术语或文件入口；kind=memory_index 是人物、经历、知识等记忆检索线索，可不填来源文件。"
    "memory_index 可填写 recall_query，命中时只给你一条临时线索，由你自己决定是否调用 recall_memory。"
    "保存时提供主词、别名、简短解释；有原文时再提供本机普通文件绝对路径和行/页/时间锚点。"
    "路径仅作来源锚点；本工具不扫描目录、不读取原文、不调用 embedding。"
    "来源原文由主人在上下文查看页主动点开后按记录 id 查看。修改或删除必须先 get 并使用回执里的 revision。",
    [
        Param("action", "string", "list/get/save/delete", required=True,
              enum=("list", "get", "save", "delete")),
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
        Param("limit", "int", "list 返回条数（1..500，默认 100）。", default=100),
    ],
    scope="记忆",
)
def association_words(
    action: str = "", id: str = "", expected_revision: Any = 0, kind: str = "glossary", term: str = "",
    aliases: Sequence[str] = (), explanation: str = "", recall_query: str = "", source_path: str = "",
    anchor: str = "", limit: Any = 100,
) -> dict[str, Any]:
    try:
        act = str(action or "").strip()
        if act == "list":
            count = 100 if limit in (None, "") else limit
            if type(count) is not int:
                raise associations.AssociationError("limit 必须是 1..500 的整数。")
            items = associations.list_records(count)
            return {"ok": True, "text": f"联想词共 {len(items)} 条。", "payload": {"items": items}}
        if act == "get":
            row = associations.get_record(id)
            if row is None:
                raise associations.NotFound("没有这条联想词。")
            return {"ok": True, "text": f"联想词 {row['id']} v{row['revision']}：{row['term']}", "payload": row}
        if act == "save":
            row = associations.save_record(
                kind=kind, term=term, aliases=aliases, explanation=explanation, recall_query=recall_query,
                source_path=source_path,
                anchor=anchor, record_id=id, expected_revision=expected_revision,
            )
            return {"ok": True, "text": f"已保存联想词「{row['term']}」v{row['revision']}。", "payload": row}
        if act == "delete":
            if not associations.delete_record(id, expected_revision):
                raise associations.NotFound("没有这条联想词。")
            return {"ok": True, "text": f"已删除联想词 {id}。", "payload": {"id": id}}
        raise associations.AssociationError("action 只能是 list、get、save 或 delete。")
    except associations.AssociationError as exc:
        return {"ok": False, "text": str(exc), "payload": None}
    except (OSError, sqlite3.Error) as exc:
        return {"ok": False, "text": f"联想词存储失败（{type(exc).__name__}）。", "payload": None}

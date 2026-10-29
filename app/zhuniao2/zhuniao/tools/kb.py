"""知识库工具：她自己记知识、自己查知识。

和「语料」分清楚——语料是**怎么说**（梗、口头禅），知识库是**知道什么**
（机制、做法、资料）。她学到一个能复用的东西，就记进这里；下次聊到
相关话题，brain 会自己把命中的条目塞进提示词。
"""

from __future__ import annotations

from typing import Any

from .. import corpus
from ..textutil import truncate
from . import Param, register


@register(
    "save_knowledge",
    "往自己的知识库里记一条能复用的知识（机制、做法、资料、结论，一两百字）。"
    "只记「以后还用得上」的东西；闲聊里的事实属于记忆，不要往这里塞。",
    [
        Param("标题", "string", "这条知识叫什么，几个字", required=True),
        Param("内容", "string", "知识正文，写清机制/做法/结论，100~300 字", required=True),
        Param("标签", "string", "分类，比如 游戏/技术/生活"),
    ],
    scope="知识",
)
def save_knowledge(标题: str = "", 内容: str = "", 标签: str = "", *, where_key: str = "") -> dict[str, Any]:
    title = str(标题 or "").strip()
    body = str(内容 or "").strip()
    if len(body) < 20:
        return {"ok": False, "说明": "太短了，这更像闲聊；知识至少要能写清一件事"}
    tags = [t.strip() for t in str(标签 or "").replace("，", ",").split(",") if t.strip()]
    kid = corpus.kb_keep(title, body, source="她记下的", tags=tags, where_key=where_key)
    if not kid:
        return {"ok": False, "说明": "没记上"}
    total = corpus.kb_stats()["总数"]
    return {"ok": True, "id": kid, "说明": f"记进知识库了（#{kid}，现在一共 {total} 条）：{truncate(title or body, 30)}"}


@register(
    "search_knowledge",
    "查自己的知识库。想知道某个东西自己以前记过什么，先查一下再说话，别硬编。",
    [
        Param("关键词", "string", "查什么", required=True),
        Param("条数", "int", "最多几条", default=3),
    ],
    scope="知识",
)
def search_knowledge(关键词: str = "", 条数: int = 3, *, where_key: str = "") -> dict[str, Any]:
    q = str(关键词 or "").strip()
    if not q:
        return {"ok": False, "说明": "要查什么？给个关键词"}
    hits = corpus.chat_kb_search(q, where_key=where_key, limit=max(1, min(8, int(条数 or 3))))
    if not hits:
        return {"ok": True, "说明": f"知识库里没有跟「{truncate(q, 20)}」对得上的条目"}
    lines = [f"知识库里查到 {len(hits)} 条："]
    for h in hits:
        lines.append(f"- #{h['id']}【{h['title']}】{truncate(str(h['body']), 200)}（来源：{h['source'] or '不清楚'}）")
    return {"ok": True, "说明": "\n".join(lines), "条数": len(hits)}


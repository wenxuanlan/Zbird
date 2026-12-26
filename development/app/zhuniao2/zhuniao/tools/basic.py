"""基础工具：记东西、查人、写日记、学东西。

这些是「她有记性」的抓手——模型能不能记住事，全靠这几个工具。
"""

from __future__ import annotations

from typing import Any

import sqlite3

from .. import corpus, memory, people, persona, profile_entries as pe
from ..textutil import now_ms, ts_text, truncate, weekday_cn
from . import Param, register


@register(
    "no_reply",
    "结束当前轮，不再回复。不发送消息，也不提供不回复的理由。",
    scope="通用",
)
def no_reply() -> dict[str, Any]:
    return {"ok": True, "text": "已结束本轮，不再回复。"}


@register(
    "current_time",
    "现在几点。她说「今天是几号」之前应该先问这个，别靠感觉编。",
    scope="通用",
)
def current_time() -> str:
    ts = now_ms()
    return f"{ts_text(ts, with_seconds=True)}（{weekday_cn(ts)}）"


@register(
    "remember_temp",
    "记住近期事实或心情，过几天会淡去。\n想在特定时机再想起，可用 intentions。",
    [Param("text", "string", "要记的事，一句话", required=True),
     Param("kind", "string", "分类：聊过｜追番｜要办｜心情", default="聊过")],
    scope="通用",
)
def remember_temp(text: str, kind: str = "聊过", *, where_key: str = "", who: str = "") -> dict[str, Any]:
    if len(str(text).strip()) < 2:
        return {"ok": False, "text": "这没什么好记的。"}
    mid = memory.add_short(str(text), where_key=where_key, kind=kind or "聊过")
    return {"text": f"记下了：{truncate(str(text), 60)}", "payload": {"id": mid}, "记忆": str(text)}


@register(
    "remember_long",
    "记一件长期的事。人物的偏好、经历和看法用 revise_person，避免重复记两份。",
    [Param("text", "string", "要长期记住的事", required=True),
     Param("importance", "int", "重要程度 1-5，5 最重要", default=3),
     Param("subject", "string", "关于谁的（QQ 号或名字）")],
    scope="通用",
)
def remember_long(text: str, importance: int = 3, subject: str = "", *, where_key: str = "") -> dict[str, Any]:
    mid = memory.remember(
        str(text),
        kind=memory.LONG,
        where_key=where_key,
        subject=subject,
        importance=max(1, min(5, int(importance or 3))),
        source="她自己记的",
    )
    if not mid:
        return "这件事我记过了。"
    return {"text": f"记住了：{truncate(str(text), 60)}", "payload": {"id": mid}}


@register(
    "note_person",
    "按旧栏目补一条自己的印象。聊天中优先用 who_is 查阅、revise_person 整理人物档案。",
    [Param("who", "string", "谁的 QQ 号或名字", required=True),
     Param("content", "string", "记什么", required=True),
     Param("section", "string", "栏目（必须原样选择）：" + "｜".join(pe.PROFILE_SECTIONS), required=True, enum=pe.PROFILE_SECTIONS)],
    scope="人物",
)
def note_person(who: str, content: str, section: str) -> dict[str, Any]:
    from .. import execution, memory_privacy, person_runtime
    from . import TOOLS
    ctx = execution.current()
    matches = person_runtime.matching_people(who, ctx.where_key if ctx else '')
    if len(matches) > 1:
        return {"ok": False, "text": "有同名人物，请指定 UID。"}
    person = matches[0] if matches else None
    if not person:
        return {"ok": False, "text": f"我还不认识「{who}」，先见着人再说。"}
    uid = str(person["uid"])
    try:
        if ctx and memory_privacy.trusted_target(ctx.where_key) and ctx.permits(TOOLS['revise_person']):
            title = pe.PROFILE_SECTIONS[pe.validate_section(section)]
            return person_runtime.revise(uid, [dict(title=title, content=content, basis='我的判断')])
        added = people.add_profile_memory(uid, str(content), section)
    except ValueError as exc:
        return {"ok": False, "text": str(exc)}
    name = people.display_name(person)
    if not added:
        return f"「{name}」这个已经记过了。"
    return f"记下了：{name}——{truncate(str(content), 50)}"


@register(
    "revise_person",
    "整理人物档案和我眼中的他。先查 who_is；按新材料维持、补充、修正、变化、存疑或推翻，一次提交相关栏目。",
    [Param("uid", "string", "人物 UID", required=True),
     Param("changes", "string", 'JSON 对象数组，例如 [{"title":"我眼中的他","content":"我觉得他很细心","basis":"我的判断"}]。'
           'title 可用姓名、称呼、联系方式、住址、教育、职业、作息、喜好、共同经历、我对他的感受等或自建。'
           '修改已有项填 id、version、action、reason；可填 period、task_id、同人同场合的长期记忆编号数组 memory_ids。'
           'basis 为我的判断、共同经历、本人陈述或他人转述。聊天中写自己的理解，整理时可引用消息。', required=True),
     Param("message_ids", "array", "仅整理时必填：已展示的同一会话消息 ID 字符串数组")],
    scope="人物",
)
def revise_person(uid: str, changes: Any, message_ids: list[str] | None = None) -> dict[str, Any]:
    from ..person_runtime import revise
    return revise(uid, changes, message_ids)


@register(
    "who_is",
    "查阅人物档案、当前认识和修订编号，或回看认识的变化。",
    [Param("who", "string", "名字或 QQ 号", required=True),
     Param("history", "boolean", "回看变化", default=False),
     Param("offset", "integer", "上页给出的续读字符起点", default=0)],
    scope="人物",
)
def who_is(who: str, where_key: str = "", history: bool = False, offset: int = 0) -> str:
    from .. import person_runtime
    matches = person_runtime.matching_people(who, where_key)
    if not matches:
        return f"当前会话没有「{who}」的可用人物记录。"
    if len(matches) != 1:
        return "有同名人物，请按 UID 查阅：" + '、'.join(str(p['uid']) for p in matches[:10])
    person = matches[0]
    uid = str(person["uid"])
    book = person_runtime.read(uid, where_key, history=history is True, offset=max(0, int(offset)))
    if book:
        return f"{people.chat_name(person, uid)}（{uid}）\n{book}"
    if people.legacy_retired():
        identity = "" if memory.safe_impressions_active() else people.describe(uid)
        return (identity or f"{people.chat_name(person, uid)}（{uid}）") + "\n暂无可查的档案条目。"
    desc = "（仅展示当前会话可用印象）" if memory.safe_impressions_active() else (people.describe(uid) or "（还没什么可说的）")
    imps = memory.chat_impressions(where_key, who=uid, limit=5)
    tail = ""
    if imps:
        tail = "\n印象：" + "；".join(truncate(str(i["content"]), 40) for i in imps)
    return f"{people.chat_name(person, uid)}（{uid}）\n{desc}{tail}"


@register(
    "list_people",
    "看看我认识的人（按最近聊过排）。",
    [Param("limit", "int", "看几个", default=15)],
    scope="人物",
)
def list_people(limit: int = 15, where_key: str = '') -> dict[str, Any]:
    out = people.chat_roster(where_key, int(limit))
    return out or "还没认识谁。"


@register(
    "write_diary",
    "写日记。有想说的话、今天发生了点事，就写一条。",
    [Param("content", "string", "日记内容", required=True),
     Param("mood", "string", "心情，两三个字", default="还行")],
    scope="自我",
)
def write_diary(content: str, mood: str = "还行") -> dict[str, Any]:
    if len(str(content).strip()) < 2:
        return {"ok": False, "text": "这条不写。"}
    did = memory.add_diary(str(content), mood=mood or "还行")
    return {"text": f"写进日记了（{mood}）。", "payload": {"id": did}}


@register(
    "read_diary",
    "翻翻自己以前写的日记。",
    [Param("days", "int", "往回翻几天", default=7),
     Param("limit", "int", "最多几条", default=10)],
    scope="自我",
)
def read_diary(days: int = 7, limit: int = 10, where_key: str = "") -> dict[str, Any]:
    from ..diary import chat_read

    since = now_ms() - max(1, int(days)) * 86_400_000
    out = chat_read(where_key=where_key, since_ms=since, limit=limit)
    if not out:
        return "这几天没写日记。"
    return "\n".join(f"[{ts_text(int(d['ts_ms']))}]（{d['mood']}）{truncate(str(d['content']), 80)}" for d in out)


@register(
    "read_impressions",
    "查印象账本：我对他/她的印象是怎么变的。要改或删独立印象，先 inspect_memory kind=impressions，"
    "再 edit_memory 按 id/revision 操作；note_person 写的人物四账用 kind=people。",
    [Param("who", "string", "谁的 QQ 号或名字（空=最近所有人的）")],
    scope="自我",
)
def read_impressions(who: str = "", where_key: str = "") -> dict[str, Any]:
    if who:
        from .. import person_runtime
        matches = person_runtime.matching_people(who, where_key)
        if len(matches) > 1:
            return '有同名人物，请指定 UID。'
        person = matches[0] if matches else None
        uid = str(person["uid"]) if person else str(who)
        name = people.chat_name(person, uid) if person else str(who)
        book = person_runtime.read(uid, where_key, history=True)
        if book:
            return f"关于{name}：\n{book}"
        out = memory.chat_impressions(where_key, who=uid, limit=20)
    else:
        out = memory.chat_impressions(where_key, limit=20)
        name = "大家"
    if not out:
        return (f"关于{name}，当前会话在本次检索范围内没有可展示的印象。" if memory.safe_impressions_active()
                else f"关于{name}，我还没什么印象。")
    return f"关于{name}：\n" + "\n".join(
        f"[{ts_text(int(i['ts_ms']))}] {truncate(str(i['content']), 60)}" for i in out
    )


@register(
    "keep_corpus",
    "把学到的东西存档（番剧、游戏、技术、音乐、生活……）。存下来以后就能拿出来聊。",
    [Param("content", "string", "学到了什么", required=True),
     Param("section", "string", "分栏：番剧｜游戏｜技术｜音乐｜电影｜书｜生活｜爱好｜梗｜杂", default="杂"),
     Param("topic", "string", "主题，几个字"),
     Param("source", "string", "从哪学的")],
    scope="学习",
)
def keep_corpus(content: str, section: str = "杂", topic: str = "", source: str = "") -> dict[str, Any]:
    cid = corpus.keep(str(content), section=section or "杂", topic=topic, source=source or "她自己学的")
    if not cid:
        return {"ok": False, "text": "这条没存进去（太短了）。", "payload": None}
    return {"text": f"存到「{section}」了。", "payload": {"id": cid}}


@register(
    "read_corpus",
    "翻自己存过的料（按关键词找）。",
    [Param("query", "string", "找什么", required=True),
     Param("section", "string", "限定分栏")],
    scope="学习",
)
def read_corpus(query: str, section: str = "", where_key: str = "") -> dict[str, Any]:
    out = corpus.chat_search(str(query), where_key=where_key, section=section, limit=8)
    if not out:
        return f"「{query}」在本次检索范围内没有可展示的语料。"
    corpus.mark_used([int(r["id"]) for r in out])
    return "\n".join(f"【{r['section']}】{r['topic']}：{truncate(str(r['content']), 120)}" for r in out)


@register(
    "teach",
    "任意调用者教的一句话知识（问什么答什么）。",
    [Param("question", "string", "问的是什么", required=True),
     Param("answer", "string", "该怎么答", required=True)],
    scope="学习",
)
def teach(question: str, answer: str, *, who: str = "", where_key: str = "") -> dict[str, Any]:
    # call_spec overwrites model-supplied identity with the service context.
    kid = corpus.teach(str(question), str(answer), where_key=where_key, taught_by=who)
    if not kid:
        return {"ok": False, "text": "问答为空或是已修订的旧说法。改变结论请用 inspect_memory / edit_memory。", "payload": None}
    return {"text": "记下了，下次问我我就这么答。", "payload": {"id": kid}}


@register(
    "recall_memory",
    "按意思想起人物、经历、记忆、经验和知识。可以从一件事反查是谁；填 uid 只查此人，history 回看认识变化。",
    [Param("query", "string", "想什么", required=True),
     Param("limit", "int", "最多几条", default=8),
     Param("uid", "string", "只查指定 UID 的档案"),
     Param("history", "boolean", "包含人物历史版本", default=False)],
    scope="通用",
)
def recall_memory(query: str, limit: int = 8, uid: str = '', history: bool = False, *, where_key: str = "") -> str:
    from .. import execution, person_runtime, skills
    limit = max(1, min(int(limit), 20))
    profiles = person_runtime.highlights(str(query), where_key, uid=uid, history=history is True, limit=limit)
    if uid:
        return "\n".join(profiles) or "这份档案里没找到相关内容。"
    out = memory.recall(str(query), where_key=where_key, limit=int(limit), mark=False)
    experiences = corpus.search_experience(str(query), where_key=where_key, limit=min(limit, 2))
    diagnostic = ""
    try:
        knowledge = corpus.chat_kb_search(str(query), where_key=where_key, limit=int(limit))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        knowledge = []
        diagnostic = f"知识库读取失败（{type(exc).__name__}），未据此判断没有知识。"
    from itertools import zip_longest
    sections = [(line, None) for line in profiles]
    notes = [(f"[{ts_text(int(r['ts_ms']))}] {truncate(str(r['content']), 100)}", r) for r in out]
    advice = [(f"【经验 #{r['id']}】{r['title']}：{truncate(str(r['body']), 160)}", None) for r in experiences]
    docs = []
    for row in knowledge:
        location = str(row.get('path') or '旧知识库') + (f" / {row['heading']}" if row.get('heading') else '')
        docs.append((f"【知识库 {location}】{row['title']}：{truncate(str(row['body']), 200)}", None))
    picked = [hit for group in zip_longest(sections, notes, docs, advice) for hit in group if hit][:limit]
    matches = ""
    if limit > 1 or not picked:
        free = limit - len(picked)
        matches = skills.suggestions(str(query), limit=max(1, free), context=execution.current(), where_key=where_key)
        if matches and not free:
            picked.pop()  # 给相关技能留一格；保留前面的原记忆，不增加调用者指定的条数。
    memory.mark_recalled([r for _, r in picked if r])
    lines = [line for line, _ in picked]
    if matches:
        lines.append(matches)
    if diagnostic:
        lines.append(diagnostic)
    return "\n".join(lines) or f"关于「{query}」，我想不起来什么。"


@register(
    'impression_study_page',
    '仅印象整理来源：按时间倒序分批查看材料，正文只随该来源的下一次模型请求提供。',
    [Param('uid', 'string', '可选：指定材料中的人物 UID'),
     Param('before_ts_ms', 'integer', '上一页返回的时间游标', default=0),
     Param('before_id', 'integer', '上一页返回的消息 ID 游标', default=0),
     Param('message_id', 'string', '续读长消息时用已展示的 ID，不与分页游标混用'),
     Param('offset', 'integer', '续读长消息时使用 next_offset', default=0),
     Param('profile_offset', 'integer', '配合 message_id 续看该人当前认识的后续起点', default=0),
     Param('skip_tail', 'boolean', '定时整理时明确略过已展示消息的余文', default=False),
     Param('where_key_filter', 'string', '可选：按资料中的真实会话 where_key 筛选，与 UID 筛选一起沿用'),
     Param('window', 'string', '默认续读原范围；仅周期整理可选 recent 优先看新消息', default='resume',
           enum=('resume', 'recent'))],
    scope='学习',
)
def impression_study_page(uid: str = '', before_ts_ms: int = 0, before_id: int = 0,
                          message_id: str = '', offset: int = 0, where_key_filter: str = '',
                          skip_tail: bool = False, profile_offset: int = 0, window: str = 'resume') -> dict:
    from ..daily_impressions import read_page
    return read_page(uid, before_ts_ms, before_id, message_id, offset, where_key_filter, skip_tail,
                     profile_offset, window)


@register(
    'impression_study_add',
    '仅印象整理来源：凭已展示的该人物同会话真实消息 ID 新增一条七栏印象；已纠正的内容不重学。',
    [Param('uid', 'string', '材料中该人物的 UID', required=True),
     Param('content', 'string', '观察到的、有依据的新印象', required=True),
     Param('section', 'string', '七栏目之一', required=True, enum=pe.PROFILE_SECTIONS),
     Param('message_ids', 'array', '当前页的消息 ID（十进制字符串数组，不复制资料正文）', required=True)],
    scope='学习',
)
def impression_study_add(uid: str, content: str, section: str, message_ids: list[str]) -> dict:
    from ..daily_impressions import add
    return add(uid, content, section, message_ids)


@register(
    'daily_study_add_product',
    '仅每日全局整理：凭已展示的同一真实会话的消息写一项。说法写入共享库，只选适合共享的表达，不复制私聊原文。',
    [Param('kind', 'string', '要写的分类；人物档案用 revise_person', required=True, enum=('记住', '事件', '说法')),
     Param('content', 'string', '有依据且值得保留的内容', required=True),
     Param('message_ids', 'array', '已展示的真实消息 ID（十进制字符串数组）', required=True),
     Param('uid', 'string', '记住可选该材料中的 UID'),
     Param('section', 'string', '说法选梗、黑话、口头禅或段子'),
     Param('topic', 'string', '说法必填：这种表达适用的情境'),
     Param('importance', 'integer', '记住的程度 1–5', default=3)],
    scope='学习',
)
def daily_study_add_product(kind: str, content: str, message_ids: list[str], uid: str = '',
                            section: str = '', topic: str = '', importance: int = 3) -> dict:
    from ..daily_impressions import add_product
    return add_product(kind, content, message_ids, uid, section, topic, importance)


@register(
    "my_rules",
    "看主人给我定的规矩。",
    scope="自我",
)
def my_rules() -> dict[str, Any]:
    rules = persona.active_rules(limit=20)
    if not rules:
        return "主人还没额外给我定规矩。"
    return "\n".join(f"- {r['rule']}" for r in rules)


@register(
    "learn_experience",
    "记录亲历的教训、做法和解决过程。\n可反复使用的步骤可整理到 skills。",
    [Param("title", "string", "一句话标题", required=True),
     Param("body", "string", "怎么回事、怎么解决的", required=True),
     Param("kind", "string", "类型：教训｜做法｜坑", default="教训")],
    scope="学习",
)
def learn_experience(title: str, body: str, kind: str = "教训", where_key: str = '') -> dict[str, Any]:
    from .. import execution, skills

    eid = corpus.record_experience(str(title), str(body), kind=kind or "教训", where_key=where_key)
    if not eid:
        return {"ok": False, "text": "标题为空或是已修订的旧经验。改变结论请用 inspect_memory / edit_memory。"}
    text = f"记下了经验 #{eid}：{truncate(str(title), 40)}"
    context = execution.current()
    if skills.can_suggest(context, where_key):
        text += f"\n可用 skills(action=\"find\") 找类似方法；新建或修订时用 record.experience_ids=[{eid}] 关联编号。"
        matches = skills.suggestions(str(title), context=context, where_key=where_key)
        if matches:
            text += "\n" + matches
    return {"text": text, "payload": {"id": eid}}

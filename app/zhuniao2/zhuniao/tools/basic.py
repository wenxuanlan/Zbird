"""基础工具：记东西、查人、写日记、学东西。

这些是「她有记性」的抓手——模型能不能记住事，全靠这几个工具。
"""

from __future__ import annotations

from typing import Any

from .. import corpus, memory, people, persona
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
    "记一件临时的事（今天/这两天管用，过几天就淡了）。比如「她说下周三考试」。",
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
    "记一件长期的事（很久以后还该记得的）。比如「主人不吃香菜」。",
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
    "把观察到的一个人记下来（特点/事实/话题/待办四选一）。下次遇到他就能想起来。",
    [Param("who", "string", "谁的 QQ 号或名字", required=True),
     Param("kind", "string", "类型：特点｜事实｜话题｜待办", default="事实"),
     Param("content", "string", "记什么", required=True)],
    scope="人物",
)
def note_person(who: str, content: str, kind: str = "事实") -> dict[str, Any]:
    person = people.find(str(who)) or people.get(str(who))
    if not person:
        return {"ok": False, "text": f"我还不认识「{who}」，先见着人再说。"}
    uid = str(person["uid"])
    fn = {"特点": people.add_trait, "事实": people.add_fact, "话题": people.add_topic, "待办": people.add_pending}.get(str(kind))
    if fn is None:
        return {"ok": False, "text": "类型只能是特点/事实/话题/待办。"}
    added = fn(uid, str(content))
    name = people.display_name(person)
    if not added:
        return f"「{name}」这个已经记过了。"
    people.observe(uid, trait=str(content) if kind == "特点" else "", fact=str(content) if kind == "事实" else "", topic=str(content) if kind == "话题" else "")
    return f"记下了：{name}——{truncate(str(content), 50)}"


@register(
    "who_is",
    "查一个人：我对他的印象、聊过什么、还欠他什么。",
    [Param("who", "string", "名字或 QQ 号", required=True)],
    scope="人物",
)
def who_is(who: str, where_key: str = "") -> dict[str, Any]:
    person = people.chat_find(str(who), where_key)
    if not person:
        return f"当前会话没有「{who}」的可用人物记录。"
    uid = str(person["uid"])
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
    "查印象账本：我对他/她的印象是怎么变的。",
    [Param("who", "string", "谁的 QQ 号或名字（空=最近所有人的）")],
    scope="自我",
)
def read_impressions(who: str = "", where_key: str = "") -> dict[str, Any]:
    if who:
        person = people.chat_find(str(who), where_key)
        uid = str(person["uid"]) if person else str(who)
        name = people.chat_name(person, uid) if person else str(who)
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
    "主人教的一句话知识（问什么答什么）。只有主人教的时候才用。",
    [Param("question", "string", "问的是什么", required=True),
     Param("answer", "string", "该怎么答", required=True)],
    scope="学习",
)
def teach(question: str, answer: str, *, who: str = "", where_key: str = "") -> dict[str, Any]:
    # call_spec overwrites model-supplied identity with the service context.
    if not persona.is_master(who):
        return {"ok": False, "text": "只有主人可以教我问答。", "error_code": "master_required", "payload": None}
    kid = corpus.teach(str(question), str(answer), where_key=where_key, taught_by=who)
    if not kid:
        return {"ok": False, "text": "这句没记住（问或答是空的）。", "payload": None}
    return {"text": "记下了，下次问我我就这么答。", "payload": {"id": kid}}


@register(
    "recall_memory",
    "主动想一件事：按关键词翻自己的长期记忆和印象。",
    [Param("query", "string", "想什么", required=True),
     Param("limit", "int", "最多几条", default=8)],
    scope="通用",
)
def recall_memory(query: str, limit: int = 8, *, where_key: str = "") -> dict[str, Any]:
    out = memory.recall(str(query), where_key=where_key, limit=int(limit), mark=False)
    if not out:
        return f"关于「{query}」，我想不起来什么。"
    memory.mark_recalled(out)
    return "\n".join(
        f"[{ts_text(int(r['ts_ms']))}] {truncate(str(r['content']), 100)}" for r in out
    )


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
    "把踩过的坑记下来（以后遇到同类问题先翻这条）。",
    [Param("title", "string", "一句话标题", required=True),
     Param("body", "string", "怎么回事、怎么解决的", required=True),
     Param("kind", "string", "类型：教训｜做法｜坑", default="教训")],
    scope="学习",
)
def learn_experience(title: str, body: str, kind: str = "教训", where_key: str = '') -> dict[str, Any]:
    eid = corpus.record_experience(str(title), str(body), kind=kind or "教训", where_key=where_key)
    if not eid:
        return {"ok": False, "text": "这条没记下来。"}
    return {"text": f"记下了：{truncate(str(title), 40)}", "payload": {"id": eid}}

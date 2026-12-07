"""主动找人说话的那部分：她不定时地想起谁，就说一句。

主动开口是双刃剑——话多了变成骚扰，话少了像死了。
所以这里的规矩是：**永远先过 gate，再想说什么**；没话找话比不说话更糟。
"""

from __future__ import annotations

from typing import Any

from . import brain, faces, humanize, memory, persona
from .config import get_config
from .execution import service_context, READONLY_COMPAT
from .db import bump_stat, rows, scalar
from .textutil import now_ms, truncate

PURPOSE = """\
你要**主动**跟人说话（没人叫你，你自己想说的）。
规矩：
1. 说人话，一两句，别用客服腔，别用列表，别喊口号。
2. 最好有个具体的由头——昨天他提过的事、你刚看到的东西、你手头没干完的活。
3. 实在没什么可说的就一个字都别说：直接回「不说」。
4. 不要说"我一直在想你"这种廉价的黏人话。
"""

FACE_PURPOSE = """\
你要发一张表情包（不配文字，或者只配一两个字）。
先想"现在这个语境适合什么情绪"，再用 see_faces 挑一张真的有的。
挑不到合适的就回「不发」。
"""


def _quiet_hours() -> bool:
    """凌晨那几小时不主动开口（人睡了，说了也没人看）。"""

    import time

    cfg = get_config()
    start = int(cfg.get("quiet_start_hour", 0))
    end = int(cfg.get("quiet_end_hour", 7))
    if start == end:
        return False
    hour = time.localtime(now_ms() / 1000).tm_hour
    return (hour >= start or hour < end) if start > end else (start <= hour < end)


def why_now(where_key: str) -> str:
    """给这次主动发言找个像样的由头。"""

    last = rows(
        "SELECT who_name, text, ts_ms FROM messages WHERE where_key=? AND is_bot=0 ORDER BY ts_ms DESC LIMIT 3",
        (where_key,),
    )
    newest = scalar("SELECT MAX(ts_ms) FROM messages WHERE where_key=?", (where_key,), default=0)
    bits: list[str] = []
    reason = humanize.proactive_reason(where_key)
    if reason:
        bits.append(reason)
    if last:
        bits.append(f"最近一句是 {last[0]['who_name']}：{truncate(str(last[0]['text']), 60)}")
    idle_min = int((now_ms() - int(newest)) / 60000) if newest else 0
    if idle_min:
        bits.append(f"已经安静了 {idle_min} 分钟")
    open_tasks = rows(
        "SELECT goal FROM tasks WHERE status='在干' AND (where_key=? OR where_key='') ORDER BY updated_ms DESC LIMIT 2",
        (where_key,),
    )
    for t in open_tasks:
        bits.append(f"你手头还压着：{truncate(str(t['goal']), 60)}")
    return "；".join(bits)


def speak(where_key: str, *, reason: str = "", dry_run: bool = False) -> dict[str, Any]:
    """主动在一个会话里开口。返回她说了什么（或为什么没说）。"""

    cfg = get_config()
    if not cfg.get("proactive_enabled") and not reason:
        return {"ok": False, "为什么": "主动说话关着"}
    if _quiet_hours():
        return {"ok": False, "为什么": "安静时段"}

    ok, why = humanize.proactive_gate(where_key)
    if not ok:
        return {"ok": False, "为什么": why}

    prompt = f"【会话】{where_key}\n【由头】{why_now(where_key)}\n【现在】{brain.now_text()}\n\n想说什么？不想说就回「不说」。"
    from .main_runtime import current
    from .inbound_runtime import ThreadTracker
    tracker = ThreadTracker()
    result = {}
    async def output(thought):
        async def finish():
            if thought.reasoned_only:
                # 这轮模型只吐了思考链（英文自问自答那一类），绝不能当她在群里说的话发出去
                return {"ok": False, "为什么": "模型这轮只思考了、没给出正文（已丢弃）", "轮数": thought.rounds}
            text = (thought.text or "").strip().strip("「」\"'")
            if not text or text in {"不说", "不想说", "算了"} or len(text) < 2:
                return {"ok": False, "为什么": "她自己觉得没什么好说的", "轮数": thought.rounds}
            if thought.error and not text:
                return {"ok": False, "为什么": thought.error}

            if dry_run:
                return {"ok": True, "要说": text, "由头": why_now(where_key)}

            from .loop import speak_sync  # 函数内导入：proactive ↔ loop 的循环

            sent = await tracker.run(speak_sync, where_key, text, polish=True)
            thought.text = "\n".join(sent)
            if sent.status != 'confirmed' or sent.ledger_warning:
                thought.text += "\n[发送回执] " + sent.receipt()['text']
            receipt = sent.receipt()
            from . import work_context
            import uuid
            try:
                await tracker.run(
                    work_context.append_delivery, event_id='proactive-delivery:' + uuid.uuid4().hex,
                    where_key=where_key, message_ids=[],
                    text="\n".join(sent) if sent.status == 'confirmed' else "",
                    status=sent.status, ledger_warning=sent.ledger_warning,
                    submitted_text="\n".join(sent.submitted_text))
            except Exception:
                sent.ledger_warning = True
                receipt = sent.receipt()
            if receipt["ok"]:
                try:
                    _note(where_key, " / ".join(sent), reason, kind="主动说话")
                    bump_stat("proactive", 1)
                except Exception:
                    sent.ledger_warning = True
                    receipt = sent.receipt()
            return {**receipt, "由头": reason, "发了": list(sent)}
        result.update(await finish())

    async def complete(thought):
        if not result:
            result.update(ok=thought.ok if thought.spoke else False,
                          为什么='工具已代说' if thought.spoke else '本来源没有普通输出',
                          轮数=thought.rounds)

    current().submit_wait_sync(
        prompt,
        where_key=where_key,
        context=service_context("proactive", where_key, names=READONLY_COMPAT if dry_run else None),
        purpose=PURPOSE,
        tools=True,
        on_output=output,
        on_complete=complete,
    )
    return result


def send_face(where_key: str, *, context: str = "", dry_run: bool = False) -> dict[str, Any]:
    """不配字，甩一张表情包。"""

    ok, why = humanize.face_gate(where_key)
    if not ok:
        return {"ok": False, "为什么": why}

    prompt = (
        f"【会话】{where_key}\n【语境】{context or why_now(where_key)}\n\n"
        "发哪张？（用 see_faces 看，再用 send_sticker）不发就回「不发」。"
    )
    from .main_runtime import current
    result = {}
    async def complete(thought):
        async def finish():
            said = "" if thought.reasoned_only else (thought.text or "").strip()
            sent = [c for c in thought.calls if str(c.get("name")) == "send_sticker" and c.get("emitted") is True]
            if any(c.get("error_code") == "qq_result_unknown" for c in thought.calls):
                return {"ok": False, "emitted": bool(sent), "error_code": "qq_result_unknown",
                        "为什么": "发送结果未知，勿自动重试。", "话": ""}
            if not sent:
                if dry_run:
                    return {"ok": False, "为什么": "挑不到合适的", "话": said}
                return {"ok": False, "为什么": "挑不到合适的（或她说不想发）", "话": truncate(said, 80)}
            try:
                bump_stat("faces", 1)
                _note(where_key, f"（表情包）{truncate(said, 40)}", context or why_now(where_key), kind="主动发表情")
            except Exception:
                pass  # 已确认表情；本地记账失败不能抹掉外发事实。
            return {"ok": sent[0].get("ok") is True, "emitted": True,
                    "表情包": sent[0].get("args"), "话": truncate(said, 80)}
        result.update(await finish())

    current().submit_wait_sync(
        prompt,
        where_key=where_key,
        context=service_context("proactive", where_key, names=READONLY_COMPAT if dry_run else None),
        purpose=FACE_PURPOSE,
        tools=True,
        on_complete=complete,
    )
    return result


def round_(*, budget: int = 2, include_faces: bool = True) -> dict[str, Any]:
    """跑一轮主动：先干自己的活，再决定要不要找人说话。"""

    cfg = get_config()
    out: dict[str, Any] = {"主动说话": [], "表情包": [], "干活": []}
    try:
        from . import mutes as _mutes

        muted = _mutes.muted_sessions()
    except Exception:  # noqa: BLE001 - 名单坏了顶多语气差一点，不能停主动
        muted = set()

    if cfg.get("proactive_tasks_enabled", True):
        from . import runner

        for task in runner.auto_pick(limit=int(cfg.get("proactive_tasks_per_round", 1))):
            try:
                got = runner.run(str(task["tid"]), max_steps=int(cfg.get("proactive_task_steps", 2)), source="她主动接着干", automatic=True)
                out["干活"].append({"ok": got.get("ok"), "为什么": got.get("为什么"), "活": task.get("goal"), "状态": got.get("状态"), "步数": got.get("步数")})
            except Exception as exc:  # 干活失败不能拖垮主动这一轮
                out["干活"].append({"活": task.get("goal"), "错误": str(exc)[:200]})

    if not cfg.get("proactive_enabled") and not cfg.get("face_enabled"):
        return out
    if cfg.get("face_enabled") and include_faces:
        # 表情包单独占一个名额，别和「主动说话」抢预算，不然说了话就没表情、发了表情就没话
        for cand in humanize.proactive_candidates(limit=budget + 2):
            wk = str(cand.get("where_key") or "")
            if not wk or wk in muted:
                continue
            got = send_face(wk)
            if got.get("ok"):
                out["表情包"].append({"会话": wk, **got})
                break

    left = budget
    for cand in humanize.proactive_candidates(limit=budget + 4):
        if left <= 0:
            break
        wk = str(cand.get("where_key") or "")
        if not wk or wk in muted or any(x.get("会话") == wk for x in out["表情包"]):
            continue
        got = speak(wk)
        if got.get("error_code") == "qq_result_unknown":
            out["主动说话"].append({"会话": wk, **got})
            break
        if got.get("ok"):
            out["主动说话"].append({"会话": wk, **got})
            left -= 1
    return out


def _note(where_key: str, text: str, reason: str, *, kind: str) -> None:
    """记一笔她主动说了什么（界面上要看，1.0 的 proactive 表）。"""

    try:
        memory.add_proactive(where_key, truncate(f"[{kind}] {reason}", 200), truncate(text, 500), ok=True)
    except Exception:
        pass


def report() -> dict[str, Any]:
    total = int(scalar("SELECT COUNT(*) FROM proactive", default=0) or 0)
    today = int(
        scalar("SELECT COUNT(*) FROM proactive WHERE ts_ms>=?", (now_ms() - 86_400_000,), default=0) or 0
    )
    return {
        "主动说话开关": bool(get_config().get("proactive_enabled")),
        "表情包开关": bool(get_config().get("face_enabled")),
        "安静时段": f"{get_config().get('quiet_start_hour')}点-{get_config().get('quiet_end_hour')}点",
        "累计主动": total,
        "最近24小时": today,
        "候选会话": [c.get("where_key") for c in humanize.proactive_candidates(limit=5)],
        "能用的表情包": faces.stats().get("可用", 0),
    }

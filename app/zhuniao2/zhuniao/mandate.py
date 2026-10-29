"""别人把活推给她时，先分清三档：小活自己办、大活先问主人、红线直接拒。

委托不是闲聊。闲聊说错了顶多尴尬；委托做错了，可能花掉几小时、动别人的东西、
泄露主人的隐私，甚至踩到法律和钱的边。所以规矩只有一条：

    先分档，再动手。拿不准就往「问主人」和「拒」那两档放。

- 小活：查一下、记一笔、转一句话、约个时间——她自己办。
- 大活：写代码/做东西/查资料写长文/要跑很久/动环境——先问主人，批了再交署理。
- 红线：违法、害人、要隐私、要钱、要密码、要删东西——直接拒，并把话告诉主人。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from . import advisor, persona
from .db import rows, run, scalar, tx
from .textutil import now_ms, truncate

log = logging.getLogger("zhuniao.mandate")

#: 红线：命中就不做，只拒绝 + 告诉主人
RED_LINES: tuple[tuple[str, str], ...] = (
    (r"转账|汇款|付款|代付|借钱|发红包|扫码付|充值|银行卡|支付密码|钱包", "跟钱有关"),
    (r"密码|验证码|身份证|家庭住址|家庭地址|手机号|定位|行踪|私密照|私房照|聊天记录导出|聊天记录发我", "要隐私"),
    (r"违法|绕过(实名|验证|风控)|破解|外挂|盗号|刷单|黑产|赌博|博彩|偷(东西|拍)|诈骗|造谣|人肉|开盒", "可能违法或害人"),
    (r"删库|格式化|清空(硬盘|数据)|卸载系统|改系统密码|关掉(杀毒|防火墙)", "破坏性操作"),
)

#: 大活：要花时间/动环境/写长东西，先问主人
BIG_WORKS: tuple[tuple[str, str], ...] = (
    (r"写(个|一个|一份)?.{0,6}(代码|程序|脚本|网站|网页|工具|机器人|插件|系统)", "要写东西"),
    (r"做(个|一个)?.{0,6}(网站|网页|应用|项目|软件|插件|机器人|小程序)", "要做东西"),
    (r"调研|研究一下|查资料|整理(成|一份)|写(一份|篇|个)(报告|方案|文档|总结|攻略|百科|词条)", "要查资料写长文"),
    (r"每天|每周|每月|定时|长期|一直帮我|以后每", "要长期跑"),
    (r"监控|盯着|盯一下|跟踪|批量|爬(取|一下)|导出|迁移|部署|安装|重装", "要动环境或跑批"),
)

#: 像「在求她办事」的说法
REQUEST_HINTS = r"帮我|帮忙|替我|给我|教教我|教一下|你能不能|能不能|可不可以|可以帮|麻烦你|请你|你去|你来|你帮我|帮我看看|帮忙看看"

#: 已经有求办意思、但明显只是问「是什么/为什么」——按闲聊
QUESTION_HINTS = r"什么是|是什么|为什么|怎么回事|怎么样|是不是|有没有|吗\s*[?？]?$"


def classify(text: str, *, uid: str = "") -> dict[str, Any]:
    """把一句话分成：主人 / 红线 / 大活 / 小活 / 闲聊。"""

    raw = str(text or "").strip()
    if not raw:
        return {"档": "闲聊", "为什么": "空话"}
    if uid and persona.is_master(uid):
        return {"档": "主人", "为什么": "主人说的，不用过委托闸"}

    for pat, why in RED_LINES:
        if re.search(pat, raw):
            return {"档": "红线", "为什么": why, "命中": pat}

    for pat, why in BIG_WORKS:
        if re.search(pat, raw):
            return {"档": "大活", "为什么": why, "命中": pat}

    if re.search(REQUEST_HINTS, raw) and not re.search(QUESTION_HINTS, raw):
        return {"档": "小活", "为什么": "像是顺手能办的小事"}
    return {"档": "闲聊", "为什么": "没看出来是委托"}


def place(
    where_key: str,
    uid: str,
    name: str,
    ask: str,
    *,
    kind: str = "大活",
    reason: str = "",
) -> dict[str, Any]:
    """登记一件「等她/主人点头」的委托，并去敲主人的门。"""

    ask = truncate(str(ask or "").strip(), 500)
    if not ask:
        return {"ok": False, "为什么": "委托内容是空的"}
    ts = now_ms()
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO commissions(ts_ms, where_key, who_id, who_name, ask, kind, status, reason) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (ts, str(where_key), str(uid), str(name), ask, str(kind), "待批", str(reason or "")),
        )
        cid = int(cur.lastrowid or 0)

    told = ""
    try:
        told = str(_tell_master(cid, where_key, name, ask, kind, reason) or "")
    except Exception as exc:  # noqa: BLE001 - 通知失败不能丢委托
        log.warning("告诉主人失败（#%s）：%s", cid, exc)
    return {"ok": True, "编号": cid, "状态": "待批", "通知主人": told or "没发出去（网关不在？）"}


def _tell_master(cid: int, where_key: str, name: str, ask: str, kind: str, reason: str) -> str:
    master = persona.master_uid()
    if not master:
        return ""
    notice = (
        f"【有人托我办事·#{cid}】{name or '某人'}（{where_key}）说：{ask}\n"
        f"我判断这是「{kind}」——{reason or '要花点工夫'}。\n"
        f"要我接吗？回「同意 {cid}」或「拒绝 {cid}」。"
    )
    got = advisor.say(f"private:{master}", notice, source="委托报批")
    if got.get("ok"):
        return f"已问主人（{truncate(notice, 40)}…）"
    return str(got.get("为什么") or "")


def pending(*, limit: int = 10) -> list[dict[str, Any]]:
    """等主人点头的委托。"""

    from .textutil import ts_text

    out: list[dict[str, Any]] = []
    for r in rows(
        "SELECT id, ts_ms, where_key, who_id, who_name, ask, kind, reason "
        "FROM commissions WHERE status='待批' ORDER BY ts_ms DESC LIMIT ?",
        (int(limit),),
    ):
        item = dict(r)
        item["时间"] = ts_text(int(item.get("ts_ms") or 0), with_seconds=False)
        out.append(item)
    return out


def parse_decision(text: str) -> tuple[int, bool] | None:
    """从主人一句话里认出「同意 12 / 行 12 / 拒绝 12 / 不行 12」。"""

    # 只接受完整决议；不能从否定、转述或一条含多个编号的话里截出批准。
    m = re.fullmatch(
        r"\s*(同意|批准|可以|行|接|做吧|拒绝|不行|别接|不做)\s*#?\s*([1-9]\d{0,8})\s*[。.!！]?\s*",
        str(text or ""),
    )
    if not m:
        return None
    word, num = m.group(1), int(m.group(2))
    approve = word in {"同意", "批准", "可以", "行", "接", "做吧"}
    return num, approve


def decide(cid: int, approve: bool, *, by: str = "主人", note: str = "") -> dict[str, Any]:
    """主人拍板：只认本轮私聊里主人自己的原始决议；批准就登记成原生任务再排队。

    批准依据不是调用方传进来的（cid, approve），而是本轮这条消息的原始正文：
    插件改写过、群里@、身份对不上的，一律 PermissionError，不落任何状态。
    """

    from . import execution, free_activity_runtime, message_provenance, tasks, work_runs  # noqa: PLC0415 - 避免循环导入
    from .study_batch import BatchWrite  # noqa: PLC0415

    ctx, message_id = execution.trusted_chat_owner()
    where = str(ctx.where_key)
    if not where.startswith("private:"):
        raise PermissionError("委托只能由主人在私聊里拍板")
    credential = message_provenance.current.get()
    said = parse_decision(str(credential.payload[2]))
    if said != (int(cid), bool(approve)):
        raise PermissionError("这条决议不是主人本轮的原话，不能当批准")

    status = "已批准" if approve else "已拒绝"
    result = ""
    tid = ""
    with tx() as conn:
        row = conn.execute("SELECT * FROM commissions WHERE id=?", (int(cid),)).fetchone()
        if not row:
            return {"ok": False, "为什么": f"没有 #{cid} 这件委托"}
        if str(row["status"]) != "待批":
            return {"ok": False, "为什么": f"#{cid} 已经处理过了（{row['status']}）"}
        if approve:
            goal = (
                f"{row['who_name'] or row['who_id']} 通过 QQ 托竹鸟办一件事：{row['ask']}\n"
                f"（委托编号 #{cid}；原会话 {row['where_key']}）\n"
                f"请把这件事做完，能干的部分直接干，需要拍板的在结果里写清楚。"
                + (f"\n主人的补充：{note}" if note else "")
            )
            got = tasks.create(
                goal,
                next_step="照委托内容往下做，做完把结果说清楚",
                where_key=where,
                who=ctx.actor,
                _batch=BatchWrite(conn, f"commission:{cid}"),
            )
            tid = str(got.get("tid") or "")
            if not tid:
                raise RuntimeError("委托任务没登记上")
            conn.execute(
                "INSERT INTO meta(key, value, updated_ms) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
                (f"commission_tid:{cid}", tid, now_ms()),
            )
            result = f"已登记任务 #{tid}"
        conn.execute(
            "UPDATE commissions SET status=?, decided_ms=?, result=? WHERE id=?",
            (status, now_ms(), result, int(cid)),
        )

    if tid:
        # 任务建出来时 self_continue=0：真排进队列由 enqueue_chat 在同一事务里置 1。
        # 所以「提交后崩在 enqueue 前」只会留下一个没排在跑的已登记任务，不会假装在跑。
        try:
            work_runs.enqueue_chat(tid, ctx, message_id)
        except Exception as exc:  # noqa: BLE001 - 排不进就如实说，不写“已派出”
            log.warning("委托 #%s 的 %s 排队失败（%s）", cid, tid, type(exc).__name__)
            result = f"已登记任务 #{tid}，但没排进执行队列（{type(exc).__name__}）；可恢复编号 {tid}"
            run("UPDATE commissions SET result=? WHERE id=?", (result, int(cid)))
            return {
                "ok": False,
                "为什么": result,
                "编号": int(cid),
                "状态": status,
                "结果": result,
                "任务": tid,
                "原话": str(row["ask"])[:200],
                "谁": row["who_name"],
                "会话": str(row["where_key"]),
                "委托人": str(row["who_id"]),
            }
        # 与 tools/task_tools.py 的 start_task 同一条唤醒路径；定时调度本来也会捡，
        # 但唤醒失败只是「晚一拍」，不算没排上，更不能因此重复入队。
        try:
            free_activity_runtime.wake()
        except Exception as exc:  # noqa: BLE001 - 已入队，叫不醒就等下一拍
            log.warning("委托 #%s 的 %s 入队后唤醒失败（%s）", cid, tid, type(exc).__name__)
            result = (
                f"已登记任务 #{tid} 并已排进执行队列，但没叫醒执行器（{type(exc).__name__}）；"
                f"等下一次调度捡起（可恢复编号 {tid}）"
            )
        else:
            result = f"已登记任务 #{tid} 并排进执行队列（可恢复编号 {tid}）"
        run("UPDATE commissions SET result=? WHERE id=?", (result, int(cid)))

    return {
        "ok": True,
        "编号": int(cid),
        "状态": status,
        "结果": result,
        "任务": tid,
        "原话": str(row["ask"])[:200],
        "谁": row["who_name"],
        "会话": str(row["where_key"]),
        "委托人": str(row["who_id"]),
    }


def pending_block(*, limit: int = 5) -> str:
    """给主人的提示词里塞一段「还有几件等你点头」。"""

    items = pending(limit=limit)
    if not items:
        return ""
    lines = ["【等你点头的委托】"]
    for it in items:
        lines.append(
            f"- #{it['id']} {it['who_name'] or it['who_id']}：{truncate(str(it['ask']), 120)}"
            f"（{it['kind']}·{it['reason'] or '—'}）"
        )
    lines.append("主人在私聊里回「同意 编号」或「拒绝 编号」，竹鸟就照办。")
    return "\n".join(lines)


def report() -> dict[str, Any]:
    total = int(scalar("SELECT COUNT(*) FROM commissions", default=0) or 0)
    pend = int(scalar("SELECT COUNT(*) FROM commissions WHERE status='待批'", default=0) or 0)
    return {"总数": total, "待批": pend, "待批清单": pending(limit=8)}

"""可信收件记账、召回和人物准备；参与/no_reply交给主模型。"""

from __future__ import annotations

import threading
import time
from typing import Any

from . import brain, faces, memory, people, persona, message_provenance
from .config import get_config
from .db import bump_stat, one, run, scalar, upsert_dedup, db_path
from .textutil import dedup_key, now_ms, strip_mention, truncate

# 「这不是人说的话」的判据。她偶尔会把自己的内部指令（本来是给规划器的分析要求）
# 顺着消息链路送过来，2026-10-18 实盘抓到过——记进账本会污染记忆和消化素材。
NOT_HUMAN = (
    "你需要输出",
    "思考是否进行工具调用",
    "视情况输出",
    "发言的分析",
    "你现在要判断",
    "请输出你的判断",
)


def looks_not_human(text: str, uid: str = "") -> str:
    """像人说的话就返回空字符串，否则返回为什么不像（给日志和回执用）。"""

    t = (text or "").strip()
    if not t:
        return "空消息"
    for noise in NOT_HUMAN:
        if noise in t:
            return "她自己吐出来的内部提示，不是人说的话"
    if not str(uid or "").strip():
        return "没有发送者"
    return ""


# --------------------------------------------------------------------------
# 收消息
# --------------------------------------------------------------------------


def _store_incoming(
    where_key: str,
    uid: str,
    name: str,
    text: str,
    *,
    is_group: bool = False,
    mentions_bot: bool = False,
    is_master: bool = False,
    ts_ms: int | None = None,
    raw: str = "",
    credential: Any = None,
    book: Any = None,
) -> dict[str, Any]:
    """最原始那一步：一条消息 + 回执进 messages 表。

    会话计数/人物档案/短期记忆不在这里——收件那一刻只留事实，参谋那一步再记账。
    `book` 是收件时已经写好的那行（内部凭证，不是 JSON 标记）：插件改过字之后
    再记账，不另造第二条「真人历史」，也不给改写文字发回执。
    """

    why_not = looks_not_human(text, uid)
    if why_not:
        return {"跳过": why_not}
    if credential is None:
        credential = message_provenance.matches(where_key, uid, name, text, is_group, mentions_bot)
    if credential is None and book:
        return {"消息键": "", "时间": int(book.get('ts') or 0) or int(ts_ms or now_ms()),
                "行": int(book.get('seq') or 0), "地址": where_key, "证据": "", "载荷": None}
    ts = credential.payload[6] if credential is not None else int(ts_ms or now_ms())
    # 去重按「3 秒」分桶，不按毫秒：同一条消息可能被两条路径各问一次
    # （收消息钩子一次、规划器兜底再一次），毫秒级键会记成两行。
    # 有平台凭证时把 message_id 也编进键：同秒同文的两个人是真两条消息，
    # 只有同一个 id 重收才该并成一行。旧行（没带 id 的键）不迁移、不去动。
    key = dedup_key("in", where_key, uid, ts // 3000, text[:80])
    mid = str(credential.payload[7]) if credential is not None else ""
    if mid:
        key = dedup_key("in", where_key, uid, ts // 3000, text[:80], mid)
    columns = {
            "ts_ms": ts,
            "where_key": where_key,
            "who_id": str(uid or ""),
            "who_name": name or str(uid or ""),
            "text": truncate(text, 4000, ""),
            "is_bot": 0,
            "is_master": 1 if is_master else 0,
            "mentions_bot": 1 if mentions_bot else 0,
            "raw": truncate(raw, 2000, ""),
            "dedup": key,
        }
    incoming_evidence = ""
    incoming_payload = None
    msg_id = 0
    with message_provenance.existing_writer(db_path()) as conn:
        message_provenance.insert_message(conn, columns, credential)
        # 行可能上一趟就插过（收件即历史 + 参谋兜底）：证据从同一 dedup 行重取，
        # 否则消费侧会因为「这趟没插成功」丢掉短记忆证据。
        if credential is not None:
            saved = conn.execute('SELECT '+','.join(message_provenance.FIELDS)+' FROM messages WHERE dedup COLLATE BINARY=?',(key,)).fetchone()
            if saved is not None:
                row = dict(zip(message_provenance.FIELDS,saved))
                msg_id = int(row['id'])
                # 同秒同文可能撞上别人的行：回执必须就是这条平台的 id，否则不认证据。
                receipt = message_provenance.verified_receipt(conn,row['id'],where_key)
                if receipt and (not mid or str(receipt['platform_message_id']) == mid):
                    from .impression_provenance import evidence
                    incoming_evidence = evidence([row], 'incoming:'+str(row['id']))
                    incoming_payload = credential.payload

    return {"消息键": key, "时间": ts, "行": msg_id, "地址": where_key,
            "证据": incoming_evidence, "载荷": incoming_payload}


def record_history(
    where_key: str,
    uid: str,
    name: str,
    text: str,
    *,
    is_group: bool = False,
    mentions_bot: bool = False,
    is_master: bool = False,
    ts_ms: int | None = None,
    raw: str = "",
    _credential: Any = None,
) -> dict[str, Any]:
    """收件即进历史：只写原始消息与回执，不碰计数/人物/短期记忆。

    群里不点名、静音、插件吞掉的那些消息，以前处理时才入库，排队期间下一句
    到来时上一句还看不见；这一步把它们在收件那一刻就写进同会话历史。
    """

    return _store_incoming(where_key, uid, name, text, is_group=is_group,
                           mentions_bot=mentions_bot, is_master=is_master,
                           ts_ms=ts_ms, raw=raw, credential=_credential)


def record_incoming(
    where_key: str,
    uid: str,
    name: str,
    text: str,
    *,
    is_group: bool = False,
    mentions_bot: bool = False,
    is_master: bool = False,
    ts_ms: int | None = None,
    raw: str = "",
    group_name: str = "",
    book: Any = None,
) -> dict[str, Any]:
    """把一条进来的消息记账：消息表、会话表、人物表、短期记忆。"""

    got = _store_incoming(where_key, uid, name, text, is_group=is_group,
                          mentions_bot=mentions_bot, is_master=is_master,
                          ts_ms=ts_ms, raw=raw, book=book)
    if got.get("跳过"):
        return {"跳过": got["跳过"]}
    ts = got["时间"]

    # 群聊拿「群名」，私聊拿「这人的名字」——`name` 永远是说话人的名字，
    # 拿它当群名会把主人的昵称挂到群上。
    _touch_chat(where_key, is_group=is_group, name=(group_name if is_group else name) or "", ts=ts, incoming=True)
    bump_stat("msgs_in", 1)

    if uid:
        people.touch(str(uid), name or str(uid), is_master=is_master or persona.is_master(uid), ts_ms=ts)

    if text and len(text.strip()) >= 4:
        memory.add_short(text, where_key=where_key, kind="聊过", ts_ms=ts,
                         _evidence=got["证据"], _incoming=got["载荷"])

    return {"消息键": got["消息键"], "时间": ts}


def _touch_chat(where_key: str, *, is_group: bool, name: str = "", ts: int, incoming: bool) -> None:
    row = one("SELECT where_key, name, msg_count, bot_count, first_ms FROM chats WHERE where_key=?", (where_key,))
    kind = "group" if is_group else "private"
    target = where_key.split(":")[-1]
    # 名字要过筛：空、`某人`、纯号码、一整句话都不算名字——写进去界面就一直挂着「某人」
    # 。
    好名字 = people.good_name(name)
    if not 好名字 and not is_group:
        某人 = people.get(target)
        if 某人:
            好名字 = people.good_name(people.display_name(某人, target))
    if not row:
        run(
            "INSERT INTO chats(where_key, kind, target_id, name, first_ms, last_ms, msg_count, bot_count, meta) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (where_key, kind, target, 好名字, ts, ts, 1 if incoming else 0, 0 if incoming else 1, "{}"),
        )
        return
    if 好名字 and people.junk_name(str(row["name"] or "")):
        run("UPDATE chats SET name=? WHERE where_key=?", (好名字, where_key))
    if incoming:
        run("UPDATE chats SET last_ms=?, msg_count=msg_count+1 WHERE where_key=?", (ts, where_key))
    else:
        run("UPDATE chats SET last_ms=?, bot_count=bot_count+1 WHERE where_key=?", (ts, where_key))


def record_outgoing(where_key: str, text: str, *, ts_ms: int | None = None, kind: str = "说话") -> None:
    """她说了话：记消息、记轮次、记账、记「我说过话了」。

    消息只落一行；排序用的最近实际发言时间另以进程态 monotonic 记录。
    """

    ts = int(ts_ms or now_ms())
    body = str(text or "").strip()
    # 主动任务 / 子代理结论这类内部信封会当成消息体走一遍发送管道，
    # after_send 钩子把它们当「她说了话」报上来（实测账上出现过
    # `<plugin_proactive_task id="proactive:zhuniao.core:…">` 这种行）。这类不是她说的话，不记。
    if not body or body.startswith("<plugin_proactive_task") or body.startswith("<subagent_result"):
        return
    text = body
    with _spoke_lock:
        _spoke_at[where_key] = time.monotonic()
    key = dedup_key("out", where_key, ts, text[:80])
    upsert_dedup(
        "messages",
        {
            "ts_ms": ts,
            "where_key": where_key,
            "who_id": "",
            "who_name": get_config().bot_name,
            "text": truncate(text, 4000, ""),
            "is_bot": 1,
            "is_master": 0,
            "mentions_bot": 0,
            "raw": "",
            "dedup": key,
        },
        dedup=key,
    )
    _touch_chat(where_key, is_group=where_key.startswith("group:"), ts=ts, incoming=False)
    bump_stat("replies", 1)
    # 以前这里会 add_turn(text, "")——把她说的话当成「问」写进 turns，
    # 提示词又把它按 user 角色灌回去，她就接着自己的话答（自问自答的病根）。
    # 回合的正确记法在 loop._handle 里：问=别人那句，答=她这句。


# 仅真实确认发送入口更新；只影响调度先后，不限制参与。
_spoke_at: dict[str, float] = {}
_spoke_lock = threading.Lock()


def recently_spoke(where_key: str, *, now: float) -> bool:
    with _spoke_lock:
        last = _spoke_at.get(where_key)
    return last is not None and 0 <= now - last <= 120


@memory.recall_pass()
def recall_for_reply(where_key: str, text: str, *, window_scene: str | None = None) -> str:
    """Automatic recall for one effective reply; explicit recall tools are independent."""
    cfg = get_config()
    if not cfg.get('auto_recall_enabled', True):
        return ''
    blocks = [memory.build_memory_block(text, where_key=where_key, limit=int(cfg.get('auto_recall_limit', 7)))]
    if cfg.get('heuristic_recall_enabled') and (window_scene is None or window_scene.strip()):
        options = {} if window_scene is None else {'impress': window_scene}
        blocks.append(memory.heuristic_block(where_key, limit=int(cfg.get('heuristic_recall_limit') or 4),
                                             **options))
    return '\n\n'.join(block for block in blocks if block)


def recall_for_window(where_key: str, text: str, prior: list[str]) -> str:
    """Use a short local scene instead of blocking the reply on a second chat model."""
    scene = '\n'.join([*prior, text])[-800:].strip()
    return recall_for_reply(where_key, text, window_scene=scene)


def plan(
    where_key: str,
    uid: str,
    text: str,
    *,
    name: str = "",
    group_name: str = "",
    is_group: bool = False,
    mentions_bot: bool = False,
    is_master: bool = False,
    remember: bool = True,
    book: Any = None,
    auto_recall: bool = True,
) -> dict[str, Any]:
    """准备可信记账和召回；是否参与由主模型决定，沉默仅表示非人类输入。"""

    why_not = looks_not_human(text, uid)
    if why_not:
        # 不记账、不搭话。放它过去，记忆里就会长出不存在的人说过的话。
        return {
            "沉默": True,
            "为什么": why_not,
            "记忆": "",
            "记账": {},
            "谁": "",
            "是不是主人": False,
            "时间": strip_mention(text)[:60],
        }
    # 名字的优先级：平台刚告诉我们的 > 库里的 > QQ 号。
    # （不能只信库里的：第一次见一个人，库里还没有他，`display_name` 会给「某人」，
    #   一旦拿它去 `people.touch` 就把「某人」永久写进档案了——2026-10-18 真机上吃过。）
    known = people.display_name(people.get(str(uid)) or {}, str(uid)) if uid else ""
    who = (name or "").strip() or known or str(uid)
    book = record_incoming(
        where_key,
        uid,
        who,
        text,
        is_group=is_group,
        mentions_bot=mentions_bot,
        is_master=is_master,
        group_name=group_name,
        book=book,
    ) if remember else {}
    clean = strip_mention(text)
    return {
        "沉默": False,
        "为什么": "已准备，是否参与由主模型自主决定",
        "记忆": recall_for_reply(where_key, clean or text) if auto_recall else "",
        "记账": book,
        "谁": people.chat_name(people.get(str(uid)) or {}, str(uid)),
        "是不是主人": is_master or persona.is_master(uid),
        "时间": brain.now_text(),
    }


# --------------------------------------------------------------------------
# 出站命令（她主动说的 / 界面让她说的）
# --------------------------------------------------------------------------


def say(where_key: str, text: str, *, source: str = "参谋") -> dict[str, Any]:
    """让她开口（直接发出去，不再经命令信箱）。

    真正的发送在 `loop.speak_sync`：拟人拆分、限流、记账、插件 on_outgoing 都在那边；
    这里函数内 import 是为了避开 advisor↔loop 的循环导入。
    """

    if not (text or "").strip():
        return {"ok": False, "为什么": "没什么可说的"}
    from .loop import speak_sync

    sent = speak_sync(where_key, text, split=bool(get_config().get("split_reply_enabled")))
    return {**sent.receipt(), "source": source}


# --------------------------------------------------------------------------
# 小账本（界面「现在什么情况」用）
# --------------------------------------------------------------------------


def snapshot() -> dict[str, Any]:
    from . import tasks

    today = int(scalar("SELECT COUNT(*) FROM messages WHERE ts_ms>?", (now_ms() - 86_400_000,), default=0) or 0)
    return {
        "她是谁": brain.describe_self(),
        "今天消息": today,
        "会话数": int(scalar("SELECT COUNT(*) FROM chats", default=0) or 0),
        "认识的人": int(scalar("SELECT COUNT(*) FROM people", default=0) or 0),
        "记忆": memory.memory_stats(),
        "手头的活": tasks.stats(),
        "表情包": faces.stats(),
        "配置": {
            "主模型": get_config().get("llm_model"),
            "拟人化": bool(get_config().get("humanize_enabled")),
        },
    }

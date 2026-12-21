"""软件的接口层：`/api/zb/*`。

界面（app\\web，React）只认这一组接口，后端实现换了界面也不用动。
约定：一律返回 JSON；出错给 400/404 + `detail`，界面直接把 detail 弹出来。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse

from .. import brain, corpus, diary as diary_mod, faces, gallery, humanize, llm
from .. import memory, mutes, people, person_book, persona, tasks, textutil
from ..config import DEFAULTS, get_config, patch_config, save_config, set_group_reception, set_group_participation
from ..db import bump_stat, db_info, one, rows, scalar, stat_snapshot
from ..logx import get_logger, tail_snapshot
from ..paths import get_paths, media_file
from ..textutil import now_ms, ts_text
from . import power

log = get_logger("zb", level="INFO")

from .manual import ManualRoute, current_manual_owner

router = APIRouter(prefix="/api/zb", tags=["竹鸟软件"], route_class=ManualRoute)


# --------------------------------------------------------------------- 小工具


def _ok(**kw: Any) -> dict[str, Any]:
    return {"ok": True, **kw}


def _mask(key: str) -> str:
    if not key:
        return ""
    return key[:6] + "…" + key[-4:] if len(key) > 12 else "…"


def _need(cond: bool, why: str) -> None:
    if not cond:
        raise HTTPException(status_code=404, detail=why)


def _rows(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in rows(sql, params)]


def _now_text() -> str:
    return ts_text(now_ms(), with_seconds=True)


# 退役入口的统一回执：只说明现状，不读历史队列/信封/工作区/密钥，也不写任何东西。
_RETIRED_HELPERS = (
    "帮手（DSH）工位已退役：写代码的活改由原生任务和执行子代理承担；"
    "旧接口不再读队列、信封或工作区，历史结果文件只留在磁盘上。"
)
_RETIRED_PROXY = (
    "模型通道凭据入口已退役：本程序不再读写代理凭据或历史信封；"
    "要连模型请在设置页改成上游直连地址并重新填写密钥（不会自动迁移旧配置）。"
)


def _retired(text: str) -> None:
    raise HTTPException(status_code=410, detail=text)


@router.get("/groups")
def groups() -> dict[str, Any]:
    from ..tools import qq as qq_tools

    try:
        available, data, error = qq_tools._ask("get_group_list", {})
    except Exception:
        available, data, error = False, None, "群列表暂不可用"
    if available and not isinstance(data, list):
        available, error = False, "群列表格式错误"
    cfg = get_config()
    disabled = cfg.get("qq_disabled_groups", [])
    participation = {item["id"]: item for item in cfg.get("qq_group_participation", [])}
    merged: dict[str, dict[str, Any]] = {}
    for item in data if available else []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("group_id", item.get("groupCode"))
        gid = str(raw_id) if type(raw_id) in (str, int) else ""
        if not re.fullmatch(r"[1-9][0-9]*", gid):
            continue
        name = item.get("group_name", item.get("groupName"))
        merged[gid] = dict(id=gid, name=name if type(name) is str and name else gid,
                           receive_enabled=gid not in disabled)
    for gid in disabled:
        merged.setdefault(gid, dict(id=gid, name=gid, receive_enabled=False))
    for gid in participation:
        merged.setdefault(gid, dict(id=gid, name=gid, receive_enabled=gid not in disabled))
    for gid, group in merged.items():
        setting = participation.get(gid, {})
        group.update(participation_enabled=setting.get("enabled", False),
                     participation_probability=setting.get("probability", 30))
    return _ok(groups=list(merged.values()), available=bool(available), error="" if available else str(error or "群列表暂不可用"))


@router.post("/groups/{group_id}")
def group_reception(group_id: str, data: Any = Body(default=None)) -> dict[str, Any]:
    if type(data) is not dict or set(data) != {"receive_enabled"} or type(data["receive_enabled"]) is not bool:
        raise HTTPException(status_code=400, detail="只接受 receive_enabled bool")
    try:
        set_group_reception(group_id, data["receive_enabled"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _ok(id=group_id, receive_enabled=data["receive_enabled"])


@router.post("/groups/{group_id}/participation")
def group_participation(group_id: str, data: Any = Body(default=None)) -> dict[str, Any]:
    if type(data) is not dict or set(data) != {"enabled", "probability"}:
        raise HTTPException(status_code=400, detail="只接受 enabled bool 和 probability 数值")
    try:
        set_group_participation(group_id, data["enabled"], data["probability"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _ok(id=group_id, enabled=data["enabled"], probability=data["probability"])


# --------------------------------------------------------------------- 总览


PORTS_WATCH = (7712, 3000, 3001, 3080, 13000)


@router.get("/overview")
def overview() -> dict[str, Any]:
    """她此刻什么样：六个部件、模型、网关、今天的账、手里的活、记忆有多少。"""
    from .. import schedule

    cfg = get_config()
    # 跟 power.status() 共用同一份「端口批探」缓存（并行 + 3 秒），否则这 8 个端口
    # 会被串着探两遍，总览页白等 5 秒。
    ports = {str(p): v for p, v in power.ports_up(PORTS_WATCH).items()}
    today = stat_snapshot(days=1)
    today_row = today[0] if today else {}
    with_people = scalar("SELECT COUNT(1) FROM people WHERE COALESCE(name,'') NOT IN ('','某人')") or 0
    migrated = people.legacy_retired()
    return _ok(
        时间=_now_text(),
        她={
            "在跑": power.is_up("service"),
            "署理": schedule.status(),
        },
        部件=power.status()["部件"],
        模型={**llm.health(), "key": _mask(str(cfg.get("llm_api_key") or ""))},
        端口=ports,
        今天=today_row,
        今天的活=rows("SELECT status, COUNT(1) AS n FROM tasks GROUP BY status"),
        手里的活=tasks.stats(),
        账={
            "人物": scalar("SELECT COUNT(1) FROM people") or 0,
            "有名字的人物": with_people,
            "消息": scalar("SELECT COUNT(1) FROM messages") or 0,
            "她的轮次": scalar("SELECT COUNT(1) FROM turns") or 0,
            **({} if migrated else {"印象": scalar("SELECT COUNT(1) FROM impressions") or 0}),
            "日记": scalar("SELECT COUNT(1) FROM diary") or 0,
            "语料": scalar("SELECT COUNT(1) FROM corpus") or 0,
            "图库": scalar("SELECT COUNT(1) FROM gallery") or 0,
            "表情包": scalar("SELECT COUNT(1) FROM faces") or 0,
            "工具调用": scalar("SELECT COUNT(1) FROM tool_calls") or 0,
        },
        最近=_rows(
            "SELECT ts_ms, where_key, who_name, text, is_bot, is_master FROM messages ORDER BY ts_ms DESC LIMIT 12"
        ),
        记忆质量=memory.quality_report(),
        库=db_info(),
        工具箱={"工具数": __import__("zhuniao.tools", fromlist=["count"]).count()},
    )


@router.get("/system")
def system() -> dict[str, Any]:
    """路径、版本、表、脚本、端口 —— 出问题时第一个要看的地方。"""
    p = get_paths()
    return _ok(
        版本="2.0.0",
        时间=_now_text(),
        路径={
            "根": str(p.root),
            "竹鸟本体": str(p.pack),
            "界面": str(p.ui_dir),
            "数据库": str(p.db_file),
            "日志": str(p.logs_dir),
            "脚本": str(p.scripts_dir),
            "工具": str(p.tools_dir),
        },
        库=db_info(),
        脚本=sorted(x.name for x in p.scripts_dir.glob("*") if x.is_file()) if p.scripts_dir.exists() else [],
        端口={str(k): power._port_up(k) for k in PORTS_WATCH},
    )


# --------------------------------------------------------------------- 对话流


@router.get("/sessions")
def sessions(limit: int = Query(40, ge=1, le=200)) -> dict[str, Any]:
    """会话列表：群 / 私聊，各自多少条、最后一次什么时候。"""
    got = _rows(
        """
        SELECT c.where_key, c.kind, c.name, c.msg_count, c.bot_count, c.last_ms,
               (SELECT COUNT(1) FROM messages m WHERE m.where_key = c.where_key) AS n
        FROM chats c ORDER BY c.last_ms DESC LIMIT ?
        """,
        (limit,),
    )
    for g in got:
        名 = str(g.get("name") or "").strip()
        键 = str(g.get("where_key") or "")
        号 = 键.split(":")[-1]
        if 名:
            g["显示名"] = 名
        elif 键.startswith("group:"):
            g["显示名"] = f"群 {号}"
        elif 键.startswith("private:"):
            人 = people.get(号)
            g["显示名"] = f"私聊 {people.display_name(人, 号) if 人 else 号}"
        else:
            g["显示名"] = 键
    return _ok(会话=got)


@router.get("/turns")
def turns(
    where: str = Query(""),
    limit: int = Query(60, ge=1, le=400),
    offset: int = Query(0, ge=0),
    keyword: str = Query(""),
) -> dict[str, Any]:
    """对话流水（她和大家说的话都在这里）。"""
    sql = "SELECT id, ts_ms, where_key, who_id, who_name, text, is_bot, is_master FROM messages WHERE 1=1"
    params: list[Any] = []
    if where:
        sql += " AND where_key = ?"
        params.append(where)
    if keyword:
        sql += " AND text LIKE ?"
        params.append(f"%{keyword}%")
    total = scalar(sql.replace("SELECT id, ts_ms, where_key, who_id, who_name, text, is_bot, is_master", "SELECT COUNT(1)"), tuple(params)) or 0
    sql += " ORDER BY ts_ms DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    got = _rows(sql, tuple(params))
    return _ok(消息=got, 总数=total)


@router.get("/her-turns")
def her_turns(limit: int = Query(60, ge=1, le=300)) -> dict[str, Any]:
    """她说过的每一句（含当时是谁引着她说的）。"""
    return _ok(
        轮次=_rows(
            "SELECT id, ts_ms, where_key, who, text, reply, score, tags FROM turns ORDER BY ts_ms DESC LIMIT ?",
            (limit,),
        )
    )


# --------------------------------------------------------------------- 记忆：人物


@router.get("/people")
def people_list(keyword: str = Query(""), limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    from ..db import ro

    where = " FROM people WHERE 1=1"
    params: list[Any] = []
    if keyword:
        where += " AND (name LIKE ? OR nickname LIKE ? OR call_name LIKE ? OR uid LIKE ?)"
        params += [f"%{keyword}%"] * 4
    with ro() as conn:
        conn.execute("BEGIN")
        total = conn.execute("SELECT COUNT(1)" + where, params).fetchone()[0]
        got = [dict(row) for row in conn.execute(
            f"SELECT {people.IDENTITY_COLUMNS}{where} ORDER BY is_master DESC,last_seen_ms DESC,uid ASC LIMIT ? OFFSET ?",
            (*params, limit, offset))]
    for g in got:
        g["显示名"] = people.display_name(g, str(g.get("uid") or ""))
    return _ok(人物=got, 总数=total)


@router.get("/people/{uid}")
def people_one(uid: str) -> dict[str, Any]:
    person = people.get(uid)
    _need(person is not None, f"库里没有这个人：{uid}")
    assert person is not None
    book = person_book.view(uid)
    for field in people.LEDGERS:
        person.pop(field, None)
    return _ok(
        人物=person,
        显示名=people.display_name(person, uid),
        短期=memory.recent_short(f"private:{uid}", limit=30, only_days=3650),
        人物档案=book,
    )


@router.post("/people/{uid}/book")
def people_book(uid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """管理新增不关联聊天；修订沿用原条目来源。"""
    from ..db import tx

    changes = body.get("changes")
    if set(body) != {"changes"} or not isinstance(changes, list) or not changes:
        raise HTTPException(400, "请提交非空的 changes 数组")
    allowed = {"id", "version", "title", "content", "action", "reason", "period", "basis"}
    scopes: set[str] = set()
    with tx() as conn:
        _need(conn.execute("SELECT 1 FROM people WHERE uid=?", (uid,)).fetchone() is not None,
              f"库里没有这个人：{uid}")
        for change in changes:
            if not isinstance(change, dict) or set(change) - allowed:
                raise HTTPException(400, "档案参数有误，不能指定来源或凭证")
            if change.get("basis", "我的判断") != "我的判断":
                raise HTTPException(400, "管理修订不能代替真实消息作证")
            if "id" not in change and "version" not in change:
                scopes.add("")
                continue
            if (not isinstance(change.get("id"), str) or not change["id"].strip()
                    or type(change.get("version")) is not int or change["version"] < 1):
                raise HTTPException(400, "修订需要条目 id 和正整数 version")
            # 取来源、核对最新版本、追加整组修订必须在同一写事务。
            latest = conn.execute(
                "SELECT version,where_key,action FROM person_book WHERE uid=? AND id=? ORDER BY version DESC LIMIT 1",
                (uid, change["id"]),
            ).fetchone()
            if not latest or latest["version"] != change["version"] or latest["action"] in ("推翻", "删除"):
                raise HTTPException(409, "条目已变化或不属于此人，请刷新档案后重试")
            scopes.add(latest["where_key"])
        if len(scopes) != 1:
            raise HTTPException(400, "不同来源的条目请分开提交")
        try:
            written = person_book.write(conn, uid, changes, where_key=scopes.pop(), actor="management")
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
    return _ok(改了=len(written))


@router.get("/people/{uid}/profile-history")
def people_profile_history(uid: str) -> dict[str, Any]:
    """管理审计视图；旧记录没有证据时不补造来源，也不授予跨域可见性。"""
    people.require_legacy()
    history = people.profile_history(uid)
    return _ok(uid=uid, 历史=history, 当前=[entry for entry in history if entry['valid']])


@router.patch("/people/{uid}")
def people_patch(uid: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if "replace_item" in body or any(prefix + field in body for field in people.LEDGERS
                                     for prefix in ("", "加", "add_", "删")):
        people.require_legacy()
    if "replace_item" in body:
        if set(body) != {"replace_item"}:
            raise HTTPException(status_code=400, detail="replace_item 不可与其它操作混合")
        op = body["replace_item"]
        required = {"field", "index", "expected_old", "expected_snapshot", "value"}
        identity = {"entry_id", "expected_version"}
        if not isinstance(op, dict) or set(op) not in (required, required | identity):
            raise HTTPException(status_code=400, detail="replace_item 需要 field/index/expected_old/expected_snapshot/value，可附带成对 entry_id/expected_version")
        if "entry_id" in op and (not isinstance(op["entry_id"], str) or not op["entry_id"].strip()
                                 or type(op["expected_version"]) is not int or op["expected_version"] < 1):
            raise HTTPException(status_code=400, detail="entry_id 必须是非空字符串，expected_version 必须是正整数")
        try:
            changed_item = people.replace_list_item(
                uid, op["field"], op["index"], op["expected_old"], op["value"],
                expected_snapshot=op["expected_snapshot"],
                entry_id=op.get("entry_id"), expected_version=op.get("expected_version"),
            )
        except people.LegacyProfileRetired:
            raise
        except people.ListEditConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _ok(改了=[op["field"]] if changed_item else [])
    _need(people.get(uid) is not None, f"库里没有这个人：{uid}")
    changed: list[str] = []
    if "call_name" in body:
        people.set_call_name(uid, str(body["call_name"]))
        changed.append("call_name")
    if "relation" in body:
        people.set_relation(uid, str(body["relation"]))
        changed.append("relation")
    if "note" in body:
        people.set_note(uid, str(body["note"]))
        changed.append("note")
    if "name" in body:
        from ..db import run as db_run

        db_run("UPDATE people SET name = ? WHERE uid = ?", (str(body["name"]), uid))
        changed.append("name")
    for field, adder in (("traits", people.add_trait), ("facts", people.add_fact), ("topics", people.add_topic), ("pending", people.add_pending)):
        add = body.get(f"加{field}") or body.get(f"add_{field}")
        if add:
            adder(uid, str(add))
            changed.append(f"+{field}")
    for field in ("traits", "facts", "topics", "pending"):
        drop = body.get(f"删{field}")
        if drop:
            _drop_from_list(uid, field, str(drop))
            changed.append(f"-{field}")
    return _ok(改了=changed)


@router.delete("/people/{uid}")
def people_delete(uid: str) -> dict[str, Any]:
    return _ok(删了=people.delete_person(uid))


@router.post("/people/{uid}/study")
def people_study(uid: str) -> dict[str, Any]:
    """学一学：档案修订与旧印象新增量分开计数。"""
    from .. import study

    out = study.study_person(uid)
    _need(bool(out.get("ok")), str(out.get("为什么") or "没学成"))
    if people.legacy_retired():
        return _ok(档案修订=out.get("档案修订", 0))
    result = _ok(新增=out.get("新增", 0), 印象=out.get("印象") or "")
    if "档案修订" in out:
        result["档案修订"] = out["档案修订"]
    return result


def _drop_from_list(uid: str, column: str, item: str) -> None:
    people.remove_list_item(uid, column, item)


# --------------------------------------------------------------------- 记忆：流水


@router.get("/impressions")
def impressions(limit: int = Query(100, ge=1, le=500), keyword: str = Query("")) -> dict[str, Any]:
    people.require_legacy()
    sql = "SELECT * FROM impressions WHERE 1=1"
    params: list[Any] = []
    if keyword:
        sql += " AND (content LIKE ? OR who LIKE ? OR nickname LIKE ?)"
        params += [f"%{keyword}%"] * 3
    sql += " ORDER BY ts_ms DESC LIMIT ?"
    params.append(limit)
    return _ok(列表=_rows(sql, tuple(params)))


@router.delete("/impressions/{iid}")
def impression_delete(iid: int) -> dict[str, Any]:
    return _ok(删了=memory.delete_impression(iid))


@router.get("/diary")
def diary_list(limit: int = Query(100, ge=1, le=500), keyword: str = Query("")) -> dict[str, Any]:
    return _ok(列表=diary_mod.listing(limit=limit, keyword=keyword), 心情=diary_mod.moods())


@router.post("/diary")
def diary_add(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    text = str(body.get("内容") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="内容是空的")
    did = diary_mod.write(text, mood=str(body.get("心情") or ""))
    return _ok(id=did)


@router.delete("/diary/{did}")
def diary_delete(did: int) -> dict[str, Any]:
    return _ok(删了=diary_mod.forget(did))


@router.put("/diary/{did}")
def diary_edit(did: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """改一篇日记（内容/心情）。1.0 手册说日记能改能删，v2 补上这一口。"""
    from ..db import run_affected as db_del

    text = str(body.get("内容") or "").strip()
    _need(bool(text), "内容是空的")
    mood = str(body.get("心情") or "").strip()
    n = db_del(
        "UPDATE diary SET content = ?, mood = ? WHERE id = ?",
        (textutil.truncate(text, 1500, ""), mood, did),
    )
    _need(n > 0, f"日记里没有这篇：{did}")
    return _ok(改了=n)


@router.get("/corpus")
def corpus_list(section: str = Query(""), keyword: str = Query(""), limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    return _ok(列表=corpus.listing(section=section, keyword=keyword, limit=limit), 分栏=corpus.counts(), 统计=corpus.stats())


@router.post("/corpus")
def corpus_add(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    content = str(body.get("内容") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="内容是空的")
    cid = corpus.keep(
        content,
        section=str(body.get("分栏") or "杂"),
        topic=str(body.get("主题") or ""),
        source=str(body.get("来源") or "主人写的"),
        weight=int(body.get("分量") or 3),
    )
    return _ok(id=cid)


@router.get("/corpus/expressions")
def expression_states() -> dict[str, Any]:
    from .. import expression_learning
    from ..db import ro
    with ro() as conn:
        if not expression_learning.installed(conn): return _ok(列表=[])
        return _ok(列表=[dict(r) for r in conn.execute('SELECT * FROM expression_state ORDER BY rowid DESC LIMIT 200')])


@router.put("/corpus/expressions/{key}")
def expression_manual(key: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from .. import expression_learning
    from ..db import tx
    with tx() as conn:
        _need(expression_learning.installed(conn), '表达学习未显式安装')
        meaning = body.get('释义')
        _need(type(meaning) is str and 1 <= len(meaning.strip()) <= 300, '释义须为1..300字')
        _need(expression_learning.set_manual(conn, key, meaning), '表达不存在')
    return _ok(人工锁定=True)


@router.delete("/corpus/{cid}")
def corpus_delete(cid: int) -> dict[str, Any]:
    return _ok(删了=corpus.remove(cid))


@router.get("/knowledge")
def knowledge_list(keyword: str = Query(""), limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    return _ok(列表=corpus.knowledge_list(keyword=keyword, limit=limit))


@router.delete("/knowledge/{kid}")
def knowledge_delete(kid: int) -> dict[str, Any]:
    return _ok(删了=corpus.forget_knowledge(kid))


@router.get("/kb")
def kb_list(keyword: str = Query(""), limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    return _ok(列表=corpus.kb_list(keyword=keyword, limit=limit), 统计=corpus.kb_stats())


@router.post("/kb")
def kb_add(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    title = str(body.get("标题") or "").strip()
    content = str(body.get("内容") or "").strip()
    if len(content) < 20:
        raise HTTPException(status_code=400, detail="知识正文太短（至少 20 字），这更像闲聊")
    tags = [t.strip() for t in str(body.get("标签") or "").replace("，", ",").split(",") if t.strip()]
    kid = corpus.kb_keep(title, content, source=str(body.get("来源") or "主人写的"), tags=tags)
    _need(kid > 0, "没记上")
    return _ok(id=kid)


@router.delete("/kb/{kid}")
def kb_delete(kid: str) -> dict[str, Any]:
    return _ok(删了=corpus.kb_forget(kid))


@router.get("/mutes")
def mutes_list(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    return _ok(列表=mutes.list_all(limit=limit), 统计=mutes.report())


@router.post("/mutes")
def mutes_add(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    where = str(body.get("会话") or body.get("where") or "").strip()
    who = str(body.get("谁") or body.get("qq") or "").strip()
    note = str(body.get("备注") or body.get("note") or "").strip()
    got = mutes.add(where, who, note, by_who="主人")
    if not got.get("ok"):
        raise HTTPException(status_code=400, detail=str(got.get("说明") or "没记上"))
    return _ok(id=got.get("id"), 说明=got.get("说明"))


@router.delete("/mutes/{mid}")
def mutes_remove(mid: int) -> dict[str, Any]:
    got = mutes.remove(mid)
    _need(bool(got.get("ok")), str(got.get("说明") or "没撤掉"))
    return _ok(说明=got.get("说明"))


@router.get("/commissions")
def commissions_list(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
    from .. import mandate as mandate_mod

    return _ok(待批=mandate_mod.pending(limit=limit), 统计=mandate_mod.report())


@router.post("/commissions/{cid}")
def commissions_decide(cid: int) -> dict[str, Any]:
    """页面不再批准委托：不调 mandate、不伪 management 凭据，批准只走主人 QQ 私聊原始指令。"""
    raise HTTPException(
        status_code=403,
        detail="委托批准须由主人在 QQ 私聊发送“同意 编号”或“拒绝 编号”，此页面仅展示待批。",
    )


@router.get("/wiki")
def wiki_stats() -> dict[str, Any]:
    from .. import wiki as wiki_mod

    return _ok(统计=wiki_mod.stats())


@router.get("/experience")
def experience(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    return _ok(列表=corpus.experiences(limit=limit))


@router.get("/gallery")
def gallery_list(kind: str = Query(""), keyword: str = Query(""), limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    return _ok(列表=gallery.listing(kind=kind, keyword=keyword, limit=limit, offset=offset), 统计=gallery.stats())


@router.get("/gallery/{gid}/file")
def gallery_file(gid: int) -> Any:
    got = gallery.get(gid)
    _need(got is not None, f"图库里没有这条：{gid}")
    assert got is not None
    path = media_file(get_paths().gallery_dir, str(got.get("file") or ""))
    return _file_or_404(path, f"图库 #{gid}")


@router.delete("/gallery/{gid}")
def gallery_delete(gid: int, delete_file: bool = Query(False)) -> dict[str, Any]:
    return _ok(删了=gallery.remove(gid, delete_file=delete_file))


@router.get("/face-pool")
def face_pool_snapshot() -> dict[str, Any]:
    """独立收图箱的只读元数据，不提供图片预览。"""
    from .. import face_pool

    return _ok(**face_pool.snapshot())


@router.get("/faces")
def faces_list(
    emotion: str = Query(""),
    status: str = Query(""),
    keyword: str = Query(""),
    limit: int = Query(300, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    got = faces.library(emotion=emotion, status=status, keyword=keyword, limit=limit, offset=offset)
    return _ok(列表=got, 统计=faces.stats())


@router.patch("/faces/{fid}")
def faces_patch(fid: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from ..db import run as db_run

    changed: list[str] = []
    if "score" in body:
        faces.set_score(fid, float(body["score"]), note=str(body.get("note") or ""))
        changed.append("score")
    if "status" in body:
        status = str(body["status"])
        if status in (faces.STATUS_STOCK, faces.STATUS_USED, faces.STATUS_DROP):
            db_run("UPDATE faces SET status = ? WHERE id = ?", (status, fid))
            changed.append("status")
    if "tags" in body:
        db_run("UPDATE faces SET tags = ? WHERE id = ?", (str(body["tags"]), fid))
        changed.append("tags")
    if "summary" in body:
        db_run("UPDATE faces SET summary = ? WHERE id = ?", (str(body["summary"]), fid))
        changed.append("summary")
    return _ok(改了=changed)


@router.get("/faces/{fid}/file")
def faces_file(fid: int) -> Any:
    got = one("SELECT id, local_file FROM faces WHERE id = ?", (fid,))
    _need(got is not None, f"表情包里没有这条：{fid}")
    assert got is not None
    path = media_file(get_paths().faces_dir, str(got["local_file"] or ""))
    return _file_or_404(path, f"表情包 #{fid}")


@router.delete("/faces/{fid}")
def faces_delete(fid: int, delete_file: bool = Query(True)) -> dict[str, Any]:
    return _ok(删了=faces.remove(fid, delete_file=delete_file))


def _file_or_404(path: Path, what: str) -> Any:
    if not str(path) or path.name == "__没记文件名__":
        raise HTTPException(status_code=404, detail=f"{what}没记文件路径")
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail=f"{what}的文件不在磁盘上：{path}")
    return FileResponse(path)


# --------------------------------------------------------------------- 手里的活


_MONITOR_TASKS = 100        # 观察页列表最多 100 项（多出来的不回）
_MONITOR_STEPS = 100        # 观察页详情最多最近 100 步（最早的更早步骤不回）
_MONITOR_TASK_FIELDS = ("tid", "goal", "next_step", "status", "result", "fail_reason",
                        "steps", "resumes", "created_ms", "updated_ms", "engine",
                        "self_continue", "priority")
_MONITOR_STEP_FIELDS = ("n", "tool", "result", "ts_ms", "ok")


def _monitor_task(task: dict[str, Any]) -> dict[str, Any]:
    """任务摘要白名单：不带 where/who、不带步骤正文、不带步骤参数。"""

    return {key: task.get(key) for key in _MONITOR_TASK_FIELDS}


def _monitor_host() -> dict[str, Any]:
    from .. import host_commands

    return host_commands.monitor_snapshot()


@router.get("/task-monitor")
def task_monitor() -> dict[str, Any]:
    """桌面新任务观察页：只读任务摘要 + 宿主作业快照，不运行任何任务。"""

    return _ok(tasks=[_monitor_task(t) for t in tasks.listing(limit=_MONITOR_TASKS)],
               tasks_limit=_MONITOR_TASKS,
               commands=_monitor_host())


@router.get("/task-monitor/{tid}")
def task_monitor_one(tid: str) -> dict[str, Any]:
    """单个活的详情：只回最近 100 步（按执行顺序），不回步骤参数。"""

    got = tasks.get(tid)
    _need(got is not None, f"没有这个活：{tid}")
    steps = tasks.recent_steps(tid, limit=_MONITOR_STEPS)
    return _ok(task=_monitor_task(got),
               steps=[{key: step.get(key) for key in _MONITOR_STEP_FIELDS} for step in steps],
               steps_limit=_MONITOR_STEPS)


@router.get("/tasks")
def tasks_list(status: str = Query(""), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    got = tasks.listing(status=status, limit=limit)
    for g in got:
        g["步骤"] = tasks.steps_of(str(g.get("tid")), limit=200)
    return _ok(列表=got, 统计=tasks.stats(), 能开新手活=tasks.can_open()[0])


@router.post("/tasks")
def tasks_new(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    goal = str(body.get("目标") or "").strip()
    if not goal:
        raise HTTPException(status_code=400, detail="目标不能是空的")
    try:
        result = tasks.create(
            goal,
            next_step=str(body.get("下一步") or ""),
            where_key=str(body.get("在哪") or ""),
            who=str(body.get("谁") or "主人"),
            self_continue=bool(body.get("自己接着干", True)),
            priority=int(body.get("优先级") or 2),
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=str(result.get("为什么") or "创建任务失败"))
    tid = str(result["tid"])
    return _ok(tid=tid, 看=tasks.brief(tid))


@router.get("/tasks/{tid}")
def tasks_one(tid: str) -> dict[str, Any]:
    got = tasks.get(tid)
    _need(got is not None, f"没有这个活：{tid}")
    return _ok(活=got, 步骤=tasks.steps_of(tid, limit=200))


@router.post("/tasks/{tid}/{动作}")
def tasks_act(tid: str, 动作: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    got = tasks.get(tid)
    _need(got is not None, f"没有这个活：{tid}")
    if 动作 == "推进一步":
        from .. import runner

        return _ok(**runner.run(tid, max_steps=int(body.get("几步") or 1), source="主人从界面点的"))
    if 动作 == "干完了":
        return _ok(**tasks.finish(tid, str(body.get("结果") or "")))
    if 动作 == "算了":
        return _ok(**tasks.give_up(tid, str(body.get("为什么") or "")))
    if 动作 == "接着干":
        return _ok(**tasks.advance(tid, next_step=str(body.get("下一步") or ""), note="主人点了接着干"))
    if 动作 == "改自续":
        tasks.set_self_continue(tid, bool(body.get("自己接着干", True)))
        return _ok(自己接着干=bool(body.get("自己接着干", True)))
    raise HTTPException(status_code=400, detail=f"不认识这个动作：{动作}")


@router.get("/task-scene")
def task_scene_list() -> dict[str, Any]:
    from .. import task_scene
    try:
        from ..tools import browser
        browser_status = browser.capability_status()
    except ImportError:
        browser_status = {}
    from .. import model_usage
    listed = tasks.listing(limit=100)
    usage = model_usage.for_tasks([t["tid"] for t in listed])
    return _ok(tasks=[task_scene.view(t, usage) for t in listed],
               commands=_monitor_host(), capabilities={"browser": browser_status})


@router.get("/task-dashboard")
async def task_dashboard(request: Request) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    from .. import task_dashboard as dashboard

    # 队列快照必须在 owner 事件循环里直接读（队列非线程安全）；
    # 只读 DB 的部分再丢线程池，别在事件循环里阻塞。
    owner = getattr(request.app.state, "manual_owner", None)
    turn_loop = getattr(owner, "turn_loop", None)
    backlog = turn_loop.backlog() if turn_loop is not None else None
    state = await run_in_threadpool(dashboard.tables)
    return _ok(observed_ms=now_ms(), inbound=dashboard.inbound_view(backlog), **state)


@router.get("/task-scene/{tid}")
def task_scene_one(tid: str) -> dict[str, Any]:
    from .. import task_scene
    task = tasks.get(tid)
    _need(task is not None, "没有这个任务")
    run = task_scene.latest_run(tid)
    events = list(reversed(rows("SELECT * FROM work_events WHERE run_id=? ORDER BY id DESC LIMIT 100", (run["id"],)))) if run else []
    for event in events:
        try:
            event["details"] = json.loads(event["details"])
        except (ValueError, TypeError):
            event["details"] = {}
    return _ok(task=task_scene.view(task), steps=tasks.recent_steps(tid, limit=100), events=events)


@router.post("/task-scene")
def task_scene_create(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from .. import task_scene
    try:
        if set(body) - {"goal", "next_step"}:
            raise ValueError("只允许 goal/next_step；身份由可信管理入口确定")
        return task_scene.create_management(body.get("goal"), body.get("next_step"))
    except (ValueError, PermissionError) as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.post("/task-scene/{tid}/{action}")
def task_scene_action(tid: str, action: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    from .. import task_scene
    try:
        allowed = {"checkpoint": {"next_step", "note", "blocked_reason"}, "verify": {"status", "evidence"},
                   "pause": set(), "cancel": {"note"},
                   "resume": {"confirm_unknown", "note", "expected_delivery_revision", "expected_run_id"},
                   "delivery-review": {"action_id", "decision", "note"}}
        if action not in allowed or set(body) - allowed[action]:
            raise ValueError("未知动作或不允许的参数")
        if action == "checkpoint":
            return task_scene.checkpoint(tid, **body)
        if action == "verify":
            return task_scene.verify(tid, body.get("status"), body.get("evidence"), source="manual")
        if action == "delivery-review":
            from .. import task_delivery
            return task_delivery.reconcile(tid, action_id=body.get("action_id"), decision=body.get("decision"), note=body.get("note"))
        return task_scene.control(tid, action, **body)
    except (ValueError, PermissionError) as exc:
        raise HTTPException(400, detail=str(exc)) from exc


# --------------------------------------------------------------------- 插件 / 帮手 / 开关


@router.get("/plugins")
def plugins() -> dict[str, Any]:
    """竹鸟2.0 自己的插件：<根>/plugins/<id>/（plugin.json + main.py），不再是内圈那一套。"""

    from .. import plugins as plugins_mod

    return _ok(插件=plugins_mod.rows(), 目录=str(get_paths().plugins_dir))


@router.post("/plugins/{pid}/{动作}")
def plugin_action(pid: str, 动作: str) -> dict[str, Any]:
    """装上 / 停用 / 重载一个 2.0 插件（改它清单里的开关再重新加载）。"""

    from .. import plugins as plugins_mod

    if 动作 in ("装上", "启用"):
        return _ok(结果=plugins_mod.set_enabled(pid, True))
    if 动作 in ("停用", "卸下"):
        return _ok(结果=plugins_mod.set_enabled(pid, False))
    if 动作 in ("重载", "reload"):
        return _ok(结果=plugins_mod.reload(pid))
    raise HTTPException(status_code=400, detail=f"不认识这个动作：{动作}")


@router.get("/helpers")
def helpers() -> dict[str, Any]:
    """帮手工位已退役：只回固定说明，不读队列/信封/工作区。"""
    _retired(_RETIRED_HELPERS)


@router.post("/helpers/活")
def helper_task() -> dict[str, Any]:
    """旧的「派活给帮手」入口已退役：不提交、不写信封/队列。"""
    _retired(_RETIRED_HELPERS)


@router.get("/power")
def power_status() -> dict[str, Any]:
    return _ok(**power.status(), 说明="界面上的开关键就是调这几个部件")


@router.post("/power")
def power_action(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    owner = current_manual_owner()
    deadline = time.monotonic() + owner.settings.stop_timeout_s
    key = str(body.get("部件") or "all")
    动作 = str(body.get("动作") or "start")
    if key != "all" and key not in power.ORDER and key not in power.MANUAL:
        raise HTTPException(status_code=400, detail=f"不认识这个部件：{key}（能写的是 {'、'.join((*power.ORDER, *power.MANUAL))}）")
    if 动作 == "start":
        return _ok(**(power.start_all() if key == "all" else power.start(key, owner=owner)))
    if 动作 == "stop":
        return _ok(**(power.stop_all(owner=owner, deadline=deadline) if key == "all" else power.stop(key, owner=owner, deadline=deadline)))
    if 动作 == "restart":
        return _ok(**power.restart(key, owner=owner, deadline=deadline))
    raise HTTPException(status_code=400, detail=f"不认识这个动作：{动作}")


def _setup_settings(body: dict[str, Any] | None = None) -> dict[str, Any]:
    from .. import plugins as plugins_mod
    try:
        return plugins_mod.plugin_settings("org.zhuniao.initial-setup", body)
    except RuntimeError:
        raise HTTPException(409, "初次指引插件未启用或正在启停") from None
    except Exception:
        raise HTTPException(400, "初次指引读取或保存失败，请检查输入") from None


@router.get("/setup")
def setup() -> dict[str, Any]:
    """兼容旧入口；同样经过插件启停与生命周期锁。"""
    return _setup_settings()


@router.post("/setup/owner")
def setup_owner(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if not get_config().get("webapi_token"):
        raise HTTPException(403, "请先在本机配置管理口令，再登记主人")
    return _setup_settings(body)


@router.get("/settings")
def settings() -> dict[str, Any]:
    """设置页要的全部东西：竹鸟配置、人格文件、规矩、说话闸。"""
    cfg = get_config()
    values = {k: cfg.get(k) for k in sorted(DEFAULTS) if k != "webapi_token"}
    values["llm_api_key"] = _mask(str(cfg.get("llm_api_key") or ""))
    values["embedding_key"] = _mask(str(cfg.get("embedding_key") or ""))
    return _ok(
        竹鸟配置=values,
        默认值={k: DEFAULTS[k] for k in sorted(DEFAULTS)},
        人格=persona.persona_text(),
        人格四字段=persona.persona_sections(),
        自言=persona.self_words_text(),
        记忆库关键词=persona.memory_keywords_text(),
        记忆库关键词文件=str(get_paths().memory_keywords_file),
        规矩=persona.rules_text(),
        规矩条数=len(persona.active_rules()),
        主人的规矩=persona.active_rules(limit=50),
        说话闸=_mute_state(),
        模型={**llm.health(), "key": _mask(str(cfg.get("llm_api_key") or ""))},
        配置文件=str(get_paths().config_dir / "zhuniao.toml"),
    )


@router.put("/settings")
def settings_put(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if "自言" in body and not isinstance(body["自言"], str):
        raise HTTPException(status_code=400, detail="自言必须是字符串")
    if "记忆库关键词" in body and not isinstance(body["记忆库关键词"], str):
        raise HTTPException(status_code=400, detail="记忆库关键词必须是字符串")
    changed: list[str] = []
    changes: dict[str, Any] = {}
    cfg_in = body.get("竹鸟配置")
    if cfg_in is not None:
        if not isinstance(cfg_in, dict):
            raise HTTPException(status_code=400, detail="竹鸟配置必须是对象")
        if "webapi_token" in cfg_in:
            raise HTTPException(status_code=400, detail="管理令牌只能在本机配置中修改")
        changes.update(cfg_in)
        changed += [f"配置:{k}" for k in cfg_in]
    mute = body.get("说话闸")
    if mute is not None:  # 保留旧 null = 不修改语义
        if type(mute) is not bool:
            raise HTTPException(status_code=400, detail="说话闸必须是 bool")
        changes["mute_replies"] = mute
        changed.append("说话闸")
    if body.get("主动班") is not None:
        raise HTTPException(status_code=400, detail="旧主动班已停用，请刷新设置页")
    if changes:
        try:
            patch_config(changes)  # 所有配置字段一次校验、一次原子提交
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "自言" in body:
        persona.save_self_words(body["自言"])
        changed.append("自言")
    if "记忆库关键词" in body:
        persona.save_memory_keywords(body["记忆库关键词"])
        changed.append("记忆库关键词")
    if "人格" in body:
        persona.save_persona(str(body["人格"]))
        changed.append("人格")
    if isinstance(body.get("人格四字段"), dict):
        persona.save_persona_sections(body["人格四字段"])  # 只动交来的字段，存前自动备份
        changed.append("人格四字段(" + ",".join(str(k) for k in body["人格四字段"]) + ")")
    if "规矩" in body:
        persona.save_rules(str(body["规矩"]))
        changed.append("规矩")
    return _ok(改了=changed, 说话闸=_mute_state(), 提示="人格与规矩改完立刻生效；说话闸下一句就管住；营业/安静总闸在「开关」页的 QQ 网关")


@router.post("/settings/rule")
def settings_rule(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    文本 = str(body.get("规矩") or "").strip()
    if not 文本:
        raise HTTPException(status_code=400, detail="规矩不能是空的")
    rid = persona.add_rule(文本, kind=str(body.get("类别") or "主人交代"), source="主人在界面上写的")
    return _ok(id=rid)


@router.delete("/settings/rule/{rid}")
def settings_rule_del(rid: int) -> dict[str, Any]:
    persona.deactivate_rule(rid)
    return _ok(停了=rid)


def _mute_state() -> dict[str, Any]:
    """安静模式：2.0 自己的配置项 mute_replies（发话前在 loop 里硬拦）。"""

    return {
        "在哪": "配置项 mute_replies（config/zhuniao.toml）",
        "安静模式": bool(get_config().get("mute_replies")),
    }


def _set_mute(quiet: bool) -> None:
    if type(quiet) is not bool:
        raise ValueError("说话闸必须是 bool")
    patch_config({"mute_replies": quiet})


@router.get("/memory/quality")
def memory_quality() -> dict[str, Any]:
    return _ok(**memory.quality_report())


@router.post("/memory/tidy")
def memory_tidy(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    真的删 = bool(body.get("真的删", False))
    记忆 = memory.tidy(dry_run=not 真的删)
    档案 = people.tidy(dry_run=not 真的删)
    return _ok(记忆=记忆, 档案=档案, **记忆)


@router.get("/memory/recall")
def memory_recall(
    where: str = "",
    limit: int = 4,
    印象: str = "",
    跨场合: bool = False,
    q: str = "",
) -> dict[str, Any]:
    """这会儿她会想起什么：先写一句当前局面的印象，再顺着印象去搜长期记忆。

    界面上的「试一下」打的就是这个——主人能直接看见她的记忆是不是抓对了。
    q 是试想的问题：给了就走完整召回（关键词+语义向量都在内），
    不给就只顺着场合印象想——主人才能在界面上真测到语义召回。
    """

    where = (where or "").strip()
    if not where:
        return _fail("得说清楚是哪个场合（where=group:xxx 或 private:xxx）")
    limit = max(1, min(int(limit or 4), 12))
    question = (q or "").strip()
    impress = (印象 or "").strip() or memory.impression_of(where)
    if question:
        hits = memory.recall(
            question,
            where_key=where,
            limit=limit,
        )
    else:
        hits = memory.heuristic_recall(where, impress=impress, limit=limit, cross_chat=bool(跨场合))
    return _ok(
        场合=where,
        印象=impress,
        试想=question,
        想起=[
            {
                "id": m.get("id"),
                "kind": m.get("kind"),
                "content": m.get("content"),
                "subject": m.get("subject") or "",
                "where_key": m.get("where_key") or "",
                "重要": m.get("importance"),
                "分": m.get("_score"),
            }
            for m in hits
        ],
        条数=len(hits),
        在场的人=sorted(memory.active_people(where))[:12],
    )


@router.get('/owner/study')
def owner_study_records(uid: str, limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    from ..study_owner import uid as validate_uid
    from ..study_runtime import owner_page_if_bound
    try:
        validate_uid(uid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return owner_page_if_bound(uid, read_only=True, limit=limit)


@router.post('/owner/study')
def owner_study(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from ..study_owner import uid as validate_uid
    from ..db import ro
    from ..persona import master_uid

    if set(body) != {'uid', 'confirm'} or body.get('confirm') is not True:
        raise HTTPException(400, '需要固定uid及显式确认；不接受where/force')
    try:
        owner_uid = validate_uid(body['uid'])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # Keep the owner identity check and the management route authentication.
    # The retired operation must never be widened to global/UID history access.
    with ro() as conn:
        actual = conn.execute('SELECT uid FROM people WHERE is_master=1 LIMIT 2').fetchall()
    if len(actual) != 1 or str(actual[0][0]) != owner_uid or str(master_uid()) != owner_uid:
        raise HTTPException(403, '主人身份已变更或未确认')
    raise HTTPException(410, '旧主人私聊单页整理已退役；历史记录仅供查看。')


@router.get("/study/status")
def study_status() -> dict[str, Any]:
    """Read the daily host schedule markers without scheduling any work."""
    return study_report()


@router.get("/study/report")
def study_report() -> dict[str, Any]:
    from .. import study

    return _ok(**study.report())


@router.post("/study/now")
def study_now(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """手动整理不推进自动截止点；迁移后不再展示旧印象统计。"""
    from .. import study

    result = study.manual(body)
    if people.legacy_retired():
        if isinstance(result.get("分类新增"), dict):
            result["分类新增"] = {k: v for k, v in result["分类新增"].items() if k != "印象"}
    return result


@router.get("/helpers/relay/restart")
def relay_restart() -> dict[str, Any]:
    return _ok(**power.restart("relay"))


# --------------------------------------------------------------------- 工具 / 日志


@router.get("/tools")
def tools_list() -> dict[str, Any]:
    """管理端查阅当前登记的工具，不代表每个会话都获准使用。"""
    from zhuniao import tools as tools_mod
    from zhuniao.tool_catalog import short_description

    snapshot = tools_mod.tool_snapshot()
    groups: dict[str, list[dict[str, Any]]] = {}
    for name, spec in snapshot.items():
        # @register 把模块名写入 source，插件则由 owner 持有，source 是插件编号。
        builtin = spec.owner is None and spec.source.startswith(tools_mod.__name__ + ".")
        groups.setdefault(spec.scope, []).append(
            {
                "名字": name,
                "来源": "内置" if builtin else spec.source,
                "短说明": short_description(spec.description),
                "说明": spec.description,
                "参数": [
                    {"名字": p.name, "类型": p.type, "必填": bool(p.required), "说明": p.description,
                     "默认": p.default, "可选值": list(p.enum or ())}
                    for p in (spec.params or [])
                ],
                "危险": bool(spec.danger),
            }
        )
    return _ok(总数=len(snapshot), 分组={k: sorted(v, key=lambda x: x["名字"]) for k, v in sorted(groups.items())})


@router.post("/tool")
def tool_call_zb(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from zhuniao import tools as tools_mod

    name = str(body.get("名字") or "").strip()
    spec = tools_mod.TOOLS.get(name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"没有这个工具：{name}")
    args = body.get("参数", {})
    if not isinstance(args, dict):
        raise HTTPException(status_code=400, detail="工具参数必须是 JSON 对象")
    from ..execution import management_context
    got = tools_mod.call_spec(spec, args, context=management_context(str(body.get("在哪") or ""), tool=name))
    return _ok(**got)


@router.get("/logs")
def logs(kind: str = Query("zhuniao"), lines: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
    """日志：kind 可以是 zhuniao / 服务 / 署理。"""
    p = get_paths()
    lines = max(1, min(lines, 2000))
    if kind == "zhuniao":
        filename, content = tail_snapshot(lines)
        return _ok(
            文件=filename,
            行=content,
            说明="竹鸟自己的流水账：她说了什么、记了什么、工具动过什么。",
        )
    if kind in ("模型通道", "通道", "proxy", "接线员"):
        _retired(
            "模型通道（本地代理 8890）与帮手接线员已退役：不再枚举或读取它们的活动日志；"
            "历史日志文件保留在磁盘上，本接口不删、不搬家。"
        )
    name = {"服务": "service", "署理": "worker"}.get(kind, kind)
    说明 = {
        "服务": "竹鸟服务自己的流水：接口、后台调度。",
        "署理": "署理（后台工序）每一圈干了什么：每日记忆整理、备份、日常维护。",
    }.get(kind, "竹鸟自己的日志。")
    files = sorted(p.logs_dir.glob(f"{name}*.log"))
    if not files:
        return _ok(文件="", 行=[], 说明=f"没有 {kind} 的日志文件")
    latest = max(files, key=lambda f: f.stat().st_mtime)
    return _ok(
        文件=str(latest),
        行=latest.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:],
        说明=说明,
    )


@router.get("/logs/files")
def log_files() -> dict[str, Any]:
    p = get_paths()
    out = []
    if p.logs_dir.exists():
        for f in sorted(p.logs_dir.glob("*.log")):
            out.append({"名字": f.name, "多大": f.stat().st_size, "什么时候": int(f.stat().st_mtime * 1000)})
    return _ok(文件=out)


# --------------------------------------------------------------------- 跟她说话 / 试工具


@router.post("/plan")
def plan(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """试一句的输入准备；不调用主模型，不预测是否回复，也不真发。"""
    text = str(body.get("说") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="得给一句话")
    where = str(body.get("在哪") or f"private:{persona.master_uid()}")
    return _ok(**grouped_plan(where, text))


def grouped_plan(where: str, text: str) -> dict[str, Any]:
    uid = where.split(":")[-1]
    got = advisor_plan(where, uid, text, is_group=where.startswith("group:"))
    return {**got, "输入准备": True, "说明": "这里只展示输入准备结果，未调用主模型；是否参与、回复内容及工具选择由主模型自主决定。"}


def advisor_plan(where: str, uid: str, text: str, *, is_group: bool) -> dict[str, Any]:
    from .. import advisor

    # 界面上的「试试」不能当真消息记：她没收到过这句话，记进账本就是脏数据
    # （踩过：自查脚本每跑一次就往她账本里塞一条「你在吗」）
    return advisor.plan(
        where,
        uid,
        text,
        is_group=is_group,
        is_master=(uid == persona.master_uid()),
        remember=False,
        auto_recall=False,  # 管理预览不做模型/向量召回，也不写召回使用记录。
    )


@router.post("/think")
def think(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """真的让她想一轮（会调模型，会动工具，但不会发到 QQ）。"""
    text = str(body.get("说") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="得给一句话")
    where = str(body.get("在哪") or f"private:{persona.master_uid()}")
    uid = where.split(":")[-1]
    from ..execution import management_context
    from .manual import current_manual_owner
    out = current_manual_owner().turn_loop.main_runtime.submit_wait_sync(
        text, context=management_context(where), purpose="主人在界面上试的", max_rounds=int(body.get("几轮") or 3))
    return _ok(话=out.text, 轮数=out.rounds, 工具=[c.get("name") for c in (out.calls or [])], 错误=out.error, 明细=out.as_dict())


@router.get("/humanize")
def humanize_report(text: str = Query("在忙什么呢"), where: str = Query("")) -> dict[str, Any]:
    """拟人化：这句话她会分几条、隔多久发。"""
    where = where or f"private:{persona.master_uid()}"
    got = humanize.humanize_report(text, is_group=where.startswith("group:"), mentioned=False)
    got["表情包闸"] = humanize.face_gate(where)
    return _ok(**got)


@router.get("/stats")
def stats(days: int = Query(14, ge=1, le=90)) -> dict[str, Any]:
    return _ok(每天=stat_snapshot(days=days), 记忆=memory.memory_stats())


@router.post("/tick")
def tick(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """让署理立刻走一圈（不等下一分钟）。"""
    from .. import schedule

    return _ok(**schedule.tick(heavy=bool(body.get("重活", True))))


@router.get("/time")
def time_now() -> dict[str, Any]:
    return _ok(现在=time.strftime("%Y-%m-%d %H:%M:%S"), 毫秒=now_ms(), epoch=time.time())


@router.get("/models/test")
def models_test() -> dict[str, Any]:
    """真打一次模型（界面上的「测一下」走这里，不吃那 300 秒缓存）。"""

    return _ok(模型=llm.health(force=True))


# --------------------------------------------------------------------- 模型方案历史（接口地址/模型/密钥整组保存与切换）

_CORRUPT_DETAIL = "模型方案存储不可读取或已损坏；未改动原文件，请先备份检查"


@router.get("/models/profiles")
def model_profiles_list() -> dict[str, Any]:
    """纯读：返回方案列表、当前配置（非环境变量生效值）和覆盖提示。"""

    from .. import model_profiles

    try:
        return _ok(**model_profiles.listing())
    except model_profiles.ModelProfileCorrupt:
        raise HTTPException(status_code=409, detail=_CORRUPT_DETAIL) from None
    except Exception:
        raise HTTPException(status_code=500, detail="模型方案读取失败；原文件未改动") from None


@router.post("/models/profiles")
def model_profiles_save(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """保存方案。省略 apply 时同步应用到当前配置。"""

    from .. import model_profiles

    try:
        return _ok(**model_profiles.save_and_apply(body))
    except model_profiles.ModelProfileCorrupt:
        raise HTTPException(status_code=409, detail=_CORRUPT_DETAIL) from None
    except model_profiles.ModelProfileNotFound:
        raise HTTPException(status_code=404, detail="没有这个模型方案") from None
    except model_profiles.ModelProfileSelectionStorage as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except model_profiles.ModelProfileApply:
        raise HTTPException(status_code=500,
                            detail="方案历史已保存，但当前配置未切换；原配置保持不变") from None
    except model_profiles.ModelProfileStorage:
        raise HTTPException(status_code=500,
                            detail="模型方案保存失败；历史未确认写入，原配置保持不变") from None
    except model_profiles.ModelProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=500, detail="模型方案保存失败；原配置未确认改变") from None


@router.post("/models/profiles/discover")
def model_profiles_discover(body: Any = Body(...)) -> dict[str, Any]:
    """Manually fetch the draft provider model directory without changing settings."""
    from .. import model_profiles
    from ..outbound_gate import GateClosed

    try:
        return _ok(**model_profiles.discover(body))
    except GateClosed:
        raise HTTPException(status_code=503, detail="服务正在停止") from None
    except model_profiles.ModelProfileCorrupt:
        raise HTTPException(status_code=409, detail=_CORRUPT_DETAIL) from None
    except model_profiles.ModelProfileNotFound:
        raise HTTPException(status_code=404, detail="没有这个模型方案") from None
    except model_profiles.ModelProfileDiscovery as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    except model_profiles.ModelProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=500, detail="模型探测失败") from None


@router.delete("/models/profiles/{profile_id}")
def model_profiles_delete(profile_id: int) -> dict[str, Any]:
    """只删已存方案，不改当前配置，也不向模型发起请求。"""
    from .. import model_profiles

    try:
        return _ok(**model_profiles.delete(profile_id))
    except model_profiles.ModelProfileCorrupt:
        raise HTTPException(status_code=409, detail=_CORRUPT_DETAIL) from None
    except model_profiles.ModelProfileNotFound:
        raise HTTPException(status_code=404, detail="没有这个模型方案") from None
    except model_profiles.ModelProfileStorage:
        raise HTTPException(status_code=500, detail="模型方案删除保存失败；当前配置保持不变") from None
    except model_profiles.ModelProfileError:
        raise HTTPException(status_code=400, detail="模型方案删除参数无效") from None
    except Exception:
        raise HTTPException(status_code=500, detail="模型方案删除失败；当前配置保持不变，请刷新列表确认") from None


@router.post("/models/profiles/{profile_id}/activate")
def model_profiles_activate(profile_id: int, body: Any = Body(None)) -> dict[str, Any]:
    """应用保存的方案，可选择该方案目录中的模型。"""

    from .. import model_profiles

    try:
        return _ok(**model_profiles.activate(profile_id, body))
    except model_profiles.ModelProfileCorrupt:
        raise HTTPException(status_code=409, detail=_CORRUPT_DETAIL) from None
    except model_profiles.ModelProfileNotFound:
        raise HTTPException(status_code=404, detail="没有这个模型方案") from None
    except (model_profiles.ModelProfileSwitch, model_profiles.ModelProfileStorage,
            model_profiles.ModelProfileSelectionStorage) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except model_profiles.ModelProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=500, detail="模型方案切换失败；请刷新列表确认") from None


# --------------------------------------------------------------------- 主人动手补的口（印象增删、脏行清理）


@router.post("/impressions")
def impression_add(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """主人在界面上手写一条印象/承诺（1.0 面板就有这功能）。"""
    from ..profile_entries import validate_section
    people.require_legacy()
    try:
        section = validate_section(body.get("栏目"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    content = str(body.get("内容") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="内容是空的")
    who = str(body.get("谁") or "").strip() or persona.master_uid()
    kind = str(body.get("类型") or "印象")
    rid = memory.add_impression(who, content, nickname=str(body.get("昵称") or ""),
                                kind=kind if kind in ("印象", "承诺") else "印象", section=section)
    return _ok(id=rid)


@router.delete("/messages/{mid}")
def message_delete(mid: int) -> dict[str, Any]:
    """抹掉一条说错的话（对话流页的「删」）。"""
    from ..db import tx
    from ..message_provenance import delete_message

    with tx() as conn:
        n = delete_message(conn, mid)
    _need(n > 0, f"没有这条消息：{mid}")
    return _ok(删了=n)


@router.get("/memory/short")
def memory_short(where: str = Query(""), limit: int = Query(120, ge=1, le=500)) -> dict[str, Any]:
    """临时记忆（会过期的短期上下文），跨会话列出来。"""
    where = (where or "").strip()
    if where:
        got = memory.recent_short(where, limit=limit, only_days=3650)
    else:
        got = rows(
            "SELECT * FROM memories WHERE kind=? ORDER BY ts_ms DESC LIMIT ?",
            (memory.SHORT, limit),
        )
    return _ok(列表=[dict(r) for r in got])


@router.put("/memory/short/{mid}")
def memory_short_edit(mid: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """只改短期正文；保留归属、时间、种类及原始去重身份。"""
    from ..db import tx

    text = body.get("内容")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=400, detail="内容是空的或不是文本")
    text = text.strip()
    if len(text) > 1200:  # 与 memory.remember 的正文上限一致，不静默截断草稿
        raise HTTPException(status_code=400, detail="内容不能超过 1200 字")
    with tx() as conn:
        n = conn.execute(
            "UPDATE memories SET content = ? WHERE id = ? AND kind = ?",
            (text, mid, memory.SHORT),
        ).rowcount
        _need(n > 0, f"临时记忆里没有这条：{mid}")
        # 与正文原子失效；召回另有 text_hash 校验，防在途旧索引重新落库。
        conn.execute("DELETE FROM mem_vec WHERE kind = ? AND rid = ?", ("memories", mid))
    # short-term JSONL 是无行 ID 的追加历史，沿用行级编辑约定，不改写它。
    return _ok(改了=n)


@router.delete("/memory/{mid}")
def memory_delete(mid: int) -> dict[str, Any]:
    from ..db import run_affected as db_del

    n = db_del("DELETE FROM memories WHERE id = ?", (mid,))
    _need(n > 0, f"记忆里没有这条：{mid}")
    return _ok(删了=n)


@router.get("/group-events")
def group_events_list(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    """群事件（还没攒到就是空的，不是坏了——1.0 手册原话）。"""
    return _ok(列表=_rows("SELECT id, ts_ms, group_id, event, present FROM group_events ORDER BY ts_ms DESC LIMIT ?", (limit,)))


@router.put("/group-events/{eid}")
def group_event_edit(eid: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """只改事件正文；群号、时间、参与者及去重身份保持原样。"""
    from ..db import run_affected

    text = body.get("事件")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=400, detail="事件内容是空的或不是文本")
    n = run_affected(
        "UPDATE group_events SET event = ? WHERE id = ?",
        (textutil.truncate(text.strip(), 800, ""), eid),
    )
    _need(n > 0, f"没有这条群事件：{eid}")
    return _ok(改了=n)


@router.delete("/group-events/{eid}")
def group_event_delete(eid: int) -> dict[str, Any]:
    from ..db import run_affected

    n = run_affected("DELETE FROM group_events WHERE id = ?", (eid,))
    _need(n > 0, f"没有这条群事件：{eid}")
    return _ok(删了=n)


# --------------------------------------------------------------------- 记忆向量（A_memorix 思路的语义召回，通道 = Cloudflare）


@router.get("/embedding/status")
def embedding_status() -> dict[str, Any]:
    """向量索引现状：开了没、嵌了多少、还欠多少、最近报错。"""
    from .. import embedding

    return _ok(**embedding.status())


@router.post("/embedding/reindex")
def embedding_reindex(payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    """把没嵌的记忆全嵌完（界面按钮用）。body 可给 {"limit": N} 限个量。"""
    from .. import embedding

    limit = (payload or {}).get("limit", 0)
    if limit is None:
        limit = 0
    if type(limit) is not int or limit < 0:
        raise HTTPException(status_code=400, detail="limit 必须是非负整数")
    _need(embedding.enabled(), "向量通道没开（config 里 embedding_enabled/account/key）")
    n = embedding.reindex_all(limit=limit)
    return _ok(嵌了=n, **embedding.status())


@router.post("/embedding/selftest")
def embedding_selftest() -> dict[str, Any]:
    """真打一次 CF：嵌三句中文，回报维度/延迟/分辨力（界面「测一测」按钮）。"""
    from .. import embedding

    _need(embedding.enabled(), "向量通道没开（config 里 embedding_enabled/account/key）")
    got = embedding.selftest()
    _need(got.get("通了"), f"自检没通过：{got.get('错误')}")
    return _ok(**got)


# --------------------------------------------------------------------- 原始文件（看 json/jsonl/log 原文，能整段覆盖保存）


RAW_SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "site-packages", "dist", ".pnpm"}
RAW_EXTS = {".json", ".jsonl", ".log", ".toml", ".txt", ".md", ".py", ".ps1", ".vbs", ".bak-panel"}
RAW_MAX_READ = 2 * 1024 * 1024


def _raw_target(path: str) -> Path:
    """把界面给的相对路径钉死在竹鸟根目录里，防穿越。"""
    p = get_paths()
    rel = (path or "").strip().replace("\\", "/").lstrip("/")
    _need(bool(rel), "得给一个相对路径")
    target = (p.root / rel).resolve()
    _need(str(target).startswith(str(p.root.resolve())), "不许出竹鸟的根目录")
    return target


@router.get("/raw/list")
def raw_list(dir: str = Query("")) -> dict[str, Any]:
    p = get_paths()
    root = p.root
    target = _raw_target(dir)
    _need(target.is_dir(), f"这不是个目录：{target}")
    out: list[dict[str, Any]] = []
    for f in sorted(target.iterdir()):
        if f.name in RAW_SKIP_DIRS:
            continue
        rel = str(f.relative_to(root))
        if f.is_dir():
            out.append({"名字": f.name + "/", "路径": rel, "是目录": True})
        elif f.suffix.lower() in RAW_EXTS or f.suffix.lower() == ".bak-panel" or f.name.endswith(".bak-panel"):
            st = f.stat()
            out.append({"名字": f.name, "路径": rel, "多大": st.st_size, "什么时候": int(st.st_mtime * 1000)})
        if len(out) >= 800:
            break
    return _ok(根=str(root), 目录=out)


@router.get("/raw/file")
def raw_file(path: str = Query("")) -> dict[str, Any]:
    target = _raw_target(path)
    _need(target.is_file(), f"这不是个文件：{target}")
    st = target.stat()
    _need(st.st_size <= RAW_MAX_READ, f"文件太大（{st.st_size} 字节），面板只看 2MB 以内的")
    return _ok(路径=str(target), 相对路径=str(target.relative_to(get_paths().root)), 多大=st.st_size, 原文=target.read_text(encoding="utf-8", errors="replace"))


@router.put("/raw/file")
def raw_save(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """整段覆盖保存。存之前先把原文件另存成 .bak-panel（1.0 面板的安全垫）。"""
    from ..db import run as db_run  # noqa: F401  （保持和别处一致的导入习惯）

    target = _raw_target(str(body.get("路径") or ""))
    _need(target.is_file(), f"只许覆盖已经存在的文件，不许新建：{target}")
    text = str(body.get("原文") or "")
    st = target.stat()
    _need(st.st_size <= RAW_MAX_READ, "超过 2MB 的文件不许在面板里改")
    bak = target.with_name(target.name + ".bak-panel")
    bak.write_bytes(target.read_bytes())
    target.write_text(text, encoding="utf-8")
    return _ok(改了=str(target), 备份=str(bak))


# --------------------------------------------------------------------- 模型代理凭据（不进入普通配置/备份）


def _proxy_access(request: Request) -> None:
    import secrets
    token = str(get_config().get("webapi_token") or "")
    given = request.headers.get("x-zb-token", "")
    headers = {"Cache-Control": "no-store"}
    if not token or not secrets.compare_digest(given.encode(), token.encode()):
        raise HTTPException(403, "本机授权未就绪，请通过更新后的桌面软件打开设置", headers=headers)
    origin = request.headers.get("origin")
    if (request.method != "GET" or origin is not None) and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "仅允许同源管理页面", headers=headers)
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "仅允许同源管理页面", headers=headers)


@router.api_route("/proxy-credentials", methods=["GET", "POST", "DELETE"])
async def proxy_credentials(request: Request) -> Any:
    """凭据入口已退役：先过标准认证，再固定 410；不读历史密钥/信封、不写。"""
    _proxy_access(request)
    _retired(_RETIRED_PROXY)


# --------------------------------------------------------------------- 备份 & 搬走


_ZIP_UPLOAD_LIMIT = 256 * 1024 * 1024


def _zip_limits():
    from ..migration_bundle import Limits
    return Limits(max_files=10000, max_file_bytes=_ZIP_UPLOAD_LIMIT,
                  max_total_bytes=1024 * 1024 * 1024,
                  max_archive_bytes=_ZIP_UPLOAD_LIMIT, seconds=120)


def _zip_access(request: Request) -> Path:
    """Explicit operator staging only; never accept a browser filesystem path."""
    import os
    import secrets
    import stat
    from ..db import db_path

    headers = {"Cache-Control": "no-store"}
    token = str(get_config().get("webapi_token") or "")
    given = request.headers.get("x-zb-token", "")
    origin = request.headers.get("origin", "")
    if not token or not secrets.compare_digest(given.encode(), token.encode()):
        raise HTTPException(403, "ZIP 操作需要已配置的管理令牌", headers=headers)
    if origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "ZIP 操作只允许同源管理页面", headers=headers)
    raw = os.environ.get("ZB_BACKUP_STAGING_ROOT", "")
    if not raw:
        raise HTTPException(409, "未启用：请设置独立离线目录 ZB_BACKUP_STAGING_ROOT", headers=headers)
    root = Path(raw)
    if not root.is_absolute():
        raise HTTPException(409, "离线目录必须为绝对路径", headers=headers)
    try:
        for part in (root, *root.parents):
            s = part.lstat()
            if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
                raise ValueError("linked path")
        root = root.resolve(strict=True)
        live = Path(get_paths().root).resolve()
        database = Path(db_path()).resolve()
        if not root.is_dir() or root == live or root.is_relative_to(live) or live.is_relative_to(root) or database.is_relative_to(root):
            raise ValueError("live overlap")
    except (OSError, ValueError):
        raise HTTPException(409, "离线目录不存在、含链接或与运行目录重叠", headers=headers) from None
    return root


def _zip_file(root: Path, name: str) -> Path:
    import stat
    target = root / name
    try:
        s = target.lstat()
        if not stat.S_ISREG(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400 or s.st_nlink != 1:
            raise ValueError("not private regular file")
    except (OSError, ValueError):
        raise HTTPException(404, "离线 ZIP 不存在或不是独立普通文件", headers={"Cache-Control": "no-store"}) from None
    return target


@router.post("/backup/zip/status")
def backup_zip_status(request: Request) -> Any:
    from fastapi.responses import JSONResponse
    root = _zip_access(request)
    return JSONResponse({"ok": True, "staging": str(root), "upload_limit": _ZIP_UPLOAD_LIMIT,
                         "说明": "仅处理明确提供的离线 ZIP；不采集运行中的数据库、素材或配置"},
                        headers={"Cache-Control": "no-store"})


@router.post("/backup/zip/download")
def backup_zip_download(request: Request) -> Any:
    import tempfile
    from ..migration_bundle import inspect_bundle
    root = _zip_access(request)
    source = _zip_file(root, "export.zip")
    temporary = tempfile.TemporaryDirectory(prefix="zhuniao-zip-download-")
    try:
        target = Path(temporary.name) / "export.zip"
        if source.stat().st_size > _ZIP_UPLOAD_LIMIT:
            raise ValueError("too large")
        with source.open("rb") as src, target.open("xb") as dst:
            total = 0
            while chunk := src.read(1024 * 1024):
                total += len(chunk)
                if total > _ZIP_UPLOAD_LIMIT:
                    raise ValueError("too large")
                dst.write(chunk)
        inspect_bundle(target, limits=_zip_limits())
    except Exception:
        temporary.cleanup()
        raise HTTPException(400, "离线 export.zip 校验失败或超限", headers={"Cache-Control": "no-store"}) from None

    class BundleResponse(FileResponse):
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                temporary.cleanup()
    return BundleResponse(target, filename="zhuniao-offline.zip", media_type="application/zip",
                          headers={"Cache-Control": "no-store"})


@router.post("/backup/zip/inspect")
async def backup_zip_inspect(request: Request) -> Any:
    import uuid
    from fastapi.responses import JSONResponse
    import asyncio
    from .manual import run_manual_sync
    from ..migration_bundle import inspect_bundle
    root = _zip_access(request)
    length = request.headers.get("content-length", "")
    if length and (not length.isdecimal() or int(length) > _ZIP_UPLOAD_LIMIT):
        raise HTTPException(413, "ZIP 上传超限", headers={"Cache-Control": "no-store"})
    ident = uuid.uuid4().hex
    target = root / ("upload-" + ident + ".zip")
    inspecting = False
    try:
        total = 0
        async with asyncio.timeout(120):
            with target.open("xb") as dst:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > _ZIP_UPLOAD_LIMIT:
                        raise ValueError("upload limit")
                    dst.write(chunk)
        def inspect_uploaded():
            try:
                return inspect_bundle(target, limits=_zip_limits())
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        inspecting = True
        manifest = await run_manual_sync(inspect_uploaded)
        return JSONResponse({"ok": True, "id": ident, "manifest": manifest,
                             "target": str(root / ("restored-" + ident))}, headers={"Cache-Control": "no-store"})
    except BaseException as exc:
        # Worker owns cleanup once submitted; cancellation must not unlink an open file.
        # A successfully checked but abandoned upload stays for operator cleanup.
        if not inspecting:
            target.unlink(missing_ok=True)
        if not isinstance(exc, Exception):
            raise
        raise HTTPException(400, "ZIP 检查失败或超过 256 MiB；没有恢复任何数据", headers={"Cache-Control": "no-store"}) from None


@router.post("/backup/zip/restore/{ident}")
def backup_zip_restore(ident: str, request: Request) -> Any:
    from fastapi.responses import JSONResponse
    from ..migration_bundle import restore_new_root
    root = _zip_access(request)
    if not re.fullmatch(r"[0-9a-f]{32}", ident):
        raise HTTPException(400, "无效检查编号", headers={"Cache-Control": "no-store"})
    source = _zip_file(root, "upload-" + ident + ".zip")
    try:
        result = restore_new_root(source, root / ("restored-" + ident), limits=_zip_limits())
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except Exception:
        raise HTTPException(400, "恢复未确认成功；请核验指定新根，勿盲重试。不会覆盖已有根或自动切换实例。",
                            headers={"Cache-Control": "no-store"}) from None


_BACKUP_TABLES = ("people", "impressions", "diary", "memories", "group_events", "corpus", "messages", "turns")
# 恢复权限独立于数据库结构：新增列必须显式审核，不能随 schema 自动开放。
# 已逐列核对 db.py 的 SCHEMA_STATEMENTS + COLUMN_MIGRATIONS（当前 v2）。
_BACKUP_RESTORE_COLUMNS = {
    "people": frozenset({
        "uid", "name", "nickname", "call_name", "aliases", "traits", "facts", "topics",
        "pending", "interactions", "first_seen_ms", "last_seen_ms", "is_master", "relation", "note",
    }),
    "impressions": frozenset({"id", "ts_ms", "who", "nickname", "kind", "content", "dedup"}),
    "diary": frozenset({"id", "ts_ms", "mood", "content", "tags", "dedup"}),
    "memories": frozenset({
        "id", "ts_ms", "kind", "where_key", "subject", "content", "importance", "source",
        "expires_ms", "tags", "extra", "use_count", "last_used_ms", "dedup",
    }),
    "group_events": frozenset({"id", "ts_ms", "group_id", "event", "present", "dedup"}),
    "corpus": frozenset({
        "id", "ts_ms", "section", "topic", "content", "source", "weight", "use_count",
        "last_used_ms", "tags", "dedup",
    }),
    "messages": frozenset({
        "id", "ts_ms", "where_key", "who_id", "who_name", "text", "is_bot", "is_master",
        "mentions_bot", "raw", "dedup",
    }),
    "turns": frozenset({"id", "ts_ms", "where_key", "who", "text", "reply", "score", "tags"}),
}


@router.get("/backup")
def backup_get(scope: str = Query("轻")) -> Any:
    """下载记忆包。轻装=最近 300 轮对话；全=所有历史。"""
    from fastapi.responses import Response as FastResponse
    from urllib.parse import quote

    全 = scope.strip() == "全"
    lim = "" if 全 else " ORDER BY ts_ms DESC LIMIT 300"
    migrated = people.legacy_retired()
    tables = {}
    for t in _BACKUP_TABLES:
        if migrated and t == "impressions":
            tables[t] = []
            continue
        columns = people.IDENTITY_COLUMNS if migrated and t == "people" else "*"
        tables[t] = _rows(f"SELECT {columns} FROM {t}{lim if t in ('messages', 'turns') else ''}")
    data = {
        "竹鸟备份": {
            "版本": "2.0.0",
            "轻重": "全量" if 全 else "轻装",
            "时间": _now_text(),
            **tables,
        }
    }
    body = json.dumps(data, ensure_ascii=False)
    fname = f"竹鸟记忆-{time.strftime('%Y-%m-%d')}.json"
    return FastResponse(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/backup/db")
def backup_db() -> Any:
    """下载包含已提交 WAL 的一致性数据库快照，不包含媒体等外部文件。"""
    import sqlite3
    import tempfile
    from contextlib import closing

    from starlette.background import BackgroundTask

    from ..db import db_path

    temporary = None
    handed_off = False
    try:
        dbf = db_path()
        source = Path(str(dbf)).resolve()
        _need(bool(dbf) and source.is_file(), "数据库文件不存在或不是普通文件")
        # 系统临时目录内每请求独立私有目录，不写入生产数据目录。
        temporary = tempfile.TemporaryDirectory(prefix="zhuniao-db-snapshot-")
        snapshot = Path(temporary.name) / "snapshot.db"
        # as_uri 编码空格、中文、#、% 等；mode=ro 禁止创建源及源库写入。
        # 不用业务 db.connect（它会迁移/改 PRAGMA），也不 checkpoint 源。
        deadline = time.monotonic() + 30.0

        def check_deadline(status: int, remaining: int, total: int) -> None:
            if time.monotonic() >= deadline:
                raise TimeoutError("snapshot deadline exceeded")

        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(str(snapshot))) as dst:
                src.backup(dst, pages=256, progress=check_deadline, sleep=0.05)
        class SnapshotResponse(FileResponse):
            async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    # 同步清理不含 await：发送异常或任务取消也走此路径。
                    try:
                        temporary.cleanup()
                    except OSError:
                        raise HTTPException(status_code=500, detail="数据库快照清理失败") from None

        response = SnapshotResponse(
            snapshot,
            filename=f"竹鸟-{time.strftime('%Y%m%d')}.db",
            background=BackgroundTask(temporary.cleanup),
            headers={"Cache-Control": "no-store"},
        )
        handed_off = True
        # 正常发送后 BackgroundTask 清理；finally 兜底中断，但进程强杀不保证。
        return response
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="数据库快照生成失败") from None
    finally:
        if temporary is not None and not handed_off:
            try:
                temporary.cleanup()
            except OSError:
                # 不向客户端暴露临时路径或底层错误内容。
                raise HTTPException(status_code=500, detail="数据库快照清理失败") from None


@router.post("/backup/restore")
def backup_restore(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """同一写事务内先保存八表 JSON，再整包合并；JSON 不是全库回滚镜像。"""
    import sqlite3
    import tempfile
    from contextlib import closing

    from ..db import db_path

    snapshot_dir = None
    committed = False
    try:
        _need(isinstance(body, dict), "这不是竹鸟的备份包")
        pack = body.get("竹鸟备份")
        _need(isinstance(pack, dict), "这不是竹鸟的备份包（得有「竹鸟备份」这一层）")
        assert isinstance(pack, dict)
        metadata = {"版本", "轻重", "时间"}  # backup_get 实际输出的元数据
        _need(all(t in _BACKUP_TABLES or t in metadata for t in pack), "备份包含未知项目")
        total = 0
        for t in _BACKUP_TABLES:
            if t not in pack:
                continue
            incoming = pack[t]
            _need(isinstance(incoming, list), "备份表必须是数组")
            for row in incoming:
                _need(isinstance(row, dict) and bool(row), "备份记录必须是非空对象")
                _need(all(isinstance(c, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c)
                          for c in row), "备份包含非法列名")
                mapped = [c.lower() for c in row]
                _need(len(set(mapped)) == len(mapped), "备份包含重复映射的列名")
                _need(all(c in _BACKUP_RESTORE_COLUMNS[t] for c in mapped),
                      "备份包含未获准恢复的列")
            total += len(incoming)
        _need(total > 0, "备份没有可恢复的记录")

        dbf = db_path()
        source = Path(str(dbf)).resolve()
        _need(bool(dbf) and source.is_file(), "数据库文件不存在或不是普通文件")
        # 直接连接既存实际库，禁止建库、迁移或切换 journal_mode。
        with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True,
                                     timeout=5.0, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            _need(conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "数据库无法启用外键检查")
            conn.execute("PRAGMA temp_store=MEMORY")
            try:
                conn.execute("BEGIN IMMEDIATE")
                migrated = people.legacy_retired(conn)
                if migrated and (pack.get("impressions") or any(
                        c.lower() in people.LEDGERS for row in pack.get("people", []) for c in row)):
                    _retired("旧四账和印象已退役，不能从 JSON 重新导入。未写入任何记录。")
                for t in _BACKUP_TABLES:
                    kind = conn.execute("SELECT type FROM sqlite_schema WHERE name = ?", (t,)).fetchone()
                    _need(kind is not None and kind["type"] == "table", "数据库缺少备份所需实体表")
                    columns = {r["name"].lower() for r in conn.execute(f'PRAGMA table_info("{t}")')}
                    _need(bool(columns), "数据库缺少备份所需表")
                    hidden = {r["name"].lower() for r in conn.execute(f'PRAGMA table_xinfo("{t}")')
                              if r["hidden"]}
                    for row in pack.get(t, []):
                        mapped = [c.lower() for c in row]
                        _need(all(c in columns and c not in hidden for c in mapped),
                              "备份包含数据库中不存在或不可写的列")

                # 写锁覆盖全部快照磁盘 I/O，确保快照与随后写入之间无其他写者插入。
                stamp = time.strftime("%Y%m%d-%H%M%S")
                data_dir = Path(get_paths().data_dir).resolve()
                data_dir.mkdir(parents=True, exist_ok=True)
                snapshot_dir = Path(tempfile.mkdtemp(prefix=f"backup-{stamp}-", dir=data_dir))
                for t in _BACKUP_TABLES:
                    snap = [dict(r) for r in conn.execute(f'SELECT * FROM "{t}"')]
                    (snapshot_dir / f"{t}.json").write_text(
                        json.dumps(snap, ensure_ascii=False), encoding="utf-8")

                动了: dict[str, int] = {}
                for t in _BACKUP_TABLES:
                    if t not in pack:
                        continue
                    n = 0
                    for row in pack[t]:
                        cols = list(row)
                        names = ", ".join(f'"{c}"' for c in cols)
                        placeholders = ", ".join("?" for _ in cols)
                        if t == 'people' and not migrated:
                            from ..profile_entries import revoke_uid
                            uid = next((v for k, v in row.items() if k.lower() == 'uid'), '')
                            revoke_uid(conn, str(uid), actor='restore')
                        if t in ('knowledge', 'experiences'):
                            from ..learning_provenance import revoke_replace_conflicts as revoke_learning
                            revoke_learning(conn, t, row)
                        if t == 'messages':
                            from ..message_provenance import revoke_replace_conflicts
                            revoke_replace_conflicts(conn, row)
                        if t == 'impressions':
                            from ..impression_provenance import revoke_replace_conflicts as revoke_impression
                            revoke_impression(conn, row)
                        if t == 'corpus':
                            from ..corpus_provenance import revoke_replace_conflicts as revoke_corpus
                            revoke_corpus(conn, row)
                        if t == 'memories':
                            from ..memories_provenance import revoke_replace_conflicts as revoke_memories
                            revoke_memories(conn, row)
                        if t == 'diary':
                            from ..diary_provenance import revoke_replace_conflicts as revoke_diary
                            revoke_diary(conn, row)
                        conn.execute(f'INSERT OR REPLACE INTO "{t}" ({names}) VALUES ({placeholders})',
                                     tuple(row[c] for c in cols))
                        n += 1
                    动了[t] = n
                conn.commit()
                committed = True
            finally:
                # 包括取消在内的退出都回滚未提交事务；closing 始终关闭连接。
                if conn.in_transaction:
                    conn.rollback()
        return _ok(动了=动了, 原样存到=str(snapshot_dir),
                   说明="已整包合并。写前八表 JSON 仅供核对和人工恢复参考，不是全库回滚镜像；直接导入不能撤销新增记录或其他关联变化。生成快照期间持有数据库写锁。")
    except HTTPException:
        raise
    except Exception:
        detail = "恢复事务已提交，但响应处理失败，请勿直接重试" if committed else "恢复失败，未提交恢复事务"
        if snapshot_dir is not None:
            detail += "；数据目录可能保留部分或完整写前 JSON，不能直接用于全库回滚"
        raise HTTPException(status_code=500, detail=detail) from None


# 让 lint 高兴：这些模块在别处用得到
_ = (textutil, bump_stat, save_config)

"""竹鸟界面后端：她的驾驶舱。

单进程服务，谁要跟她打交道都走这里：
- **界面**（app/web 的 dist）读她的一切、改配置、让她干活；
- **可选收件适配器**由本进程管理；QQ 直连关闭也可使用本地入口。

为什么不用 MaiBot 自己的 WebUI：那是麦麦的控制台。竹鸟要有自己的驾驶舱——
记忆、人物、活、日志、脾气，全在一页里看得到。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import advisor, brain, corpus, diary as diary_mod, faces, gallery, humanize, llm
from .. import memory, people, persona, request_options, tasks, textutil
from ..config import DEFAULTS, get_config, patch_config, save_config
from ..db import bump_stat, db_info, init_schema, meta_get, one, rows, scalar, stat_snapshot
from ..logx import get_logger, tail
from ..paths import get_paths, media_file
from ..textutil import now_ms, ts_text
from ..execution import management_context

log = get_logger("service")
from .. import __version__ as VERSION
_DEFAULT_QQ = object()


def _mask(cfg: Any) -> dict[str, Any]:
    # 历史配置文件可以原样加载；不再将旧定时找话开关暴露为当前配置。
    out = {k: v for k, v in cfg.values.items()
           if not k.startswith("proactive_") and k not in ("quiet_start_hour", "quiet_end_hour")}
    key = str(out.get("llm_api_key") or "")
    if key:
        out["llm_api_key"] = f"{key[:6]}…{key[-4:]}" if len(key) > 12 else "已设置"
    if request_options.CONFIG_KEY in out:
        # 自定义 header 的值按密钥对待：这里只留名称/有无，不留值（也不留占位串）。
        out[request_options.CONFIG_KEY] = request_options.redact(out[request_options.CONFIG_KEY])
    out["_来源"] = cfg.source
    out["_根目录"] = str(get_paths().root)
    out["_数据目录"] = str(get_paths().data_dir)
    return out


def _ok(**kw: Any) -> dict[str, Any]:
    """app.py 直挂接口的统一成功信封（zb.py 里的那份帮手只归路由用）。"""

    return {"ok": True, **kw}


def create_app(*, study_runtime: Any = None, daily_summary_runtime: Any = None, context=None,
               qq: Any = _DEFAULT_QQ, adapters: tuple[Any, ...] = ()) -> FastAPI:
    """Construct the app with an optional explicitly supplied trusted Runtime.

    No runtime is built here and no configuration automatically activates one.
    The service owner validates and owns the supplied object; None preserves
    the default unconfigured path. Schema initialization happens at startup.
    Pass qq=None for local-only wiring. Explicit adapters receive the live
    main runtime and gate in start(runtime=..., gate=...).
    """
    if context is not None:
        if adapters or (qq is not _DEFAULT_QQ and qq is not None):
            raise ValueError('adapters belong to the legacy service')
        if study_runtime is not None or daily_summary_runtime is not None:
            raise ValueError('study/daily_summary runtime belongs to the legacy service')
        from .context_app import create_context_app
        return create_context_app(context)
    from .manual import ManualRoute, run_manual_sync
    from .lifecycle import ServiceOwner

    app = FastAPI(
        title="竹鸟",
        version=VERSION,
        description="竹鸟的驾驶舱后端（记忆 / 人格 / 工具 / 任务）",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.router.route_class = ManualRoute
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---------------------------------------------------------------- 鉴权
    @app.middleware("http")
    async def _auth(request: Request, call_next):  # type: ignore[no-untyped-def]
        token = str(get_config().get("webapi_token") or "")
        path = request.url.path
        if token and path.startswith("/api") and path not in ("/api/health",):
            given = request.headers.get("x-zb-token") or request.query_params.get("token") or ""
            if given != token:
                return JSONResponse({"ok": False, "为什么": "口令不对"}, status_code=401)
        return await call_next(request)

    @app.exception_handler(people.LegacyProfileRetired)
    async def _legacy_profile_retired(request: Request, exc: people.LegacyProfileRetired) -> JSONResponse:
        # 两套路由共用；也覆盖页面打开后到实际提交之间刚完成迁移的情况。
        return JSONResponse({"ok": False, "detail": str(exc)}, status_code=410)

    @app.exception_handler(Exception)
    async def _boom(request: Request, exc: Exception) -> JSONResponse:  # type: ignore[no-untyped-def]
        log.exception("接口出错 %s: %s", request.url.path, exc)
        return JSONResponse({"ok": False, "为什么": str(exc)[:500], "接口": request.url.path}, status_code=500)

    # ================================================================ 生命周期
    from .. import plugins, schedule
    if qq is _DEFAULT_QQ:
        from .. import qq
    qq_enabled = qq is not None and bool(get_config().get("qq_enabled", True))
    from ..loop import Loop

    from ..chat_windows import ChatInbox
    turn_loop = Loop(windows=ChatInbox())
    app.state.turn_loop = turn_loop  # 本地私聊接口要把消息交给同一个 loop 排队
    from ..free_activity_runtime import Runtime as FreeActivityRuntime

    free_activity_runtime = FreeActivityRuntime(turn_loop=turn_loop)
    owner = ServiceOwner(turn_loop=turn_loop, qq=qq, qq_enabled=qq_enabled, adapters=adapters, plugins=plugins,
                         schedule=schedule, init_schema=init_schema,
                         study_runtime=study_runtime, daily_summary_runtime=daily_summary_runtime,
                         free_activity_runtime=free_activity_runtime)
    app.state.manual_owner = owner

    @app.on_event("startup")
    async def _startup() -> None:
        await owner.start()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        result = await owner.stop()
        from .. import private_chat

        private_chat.shutdown()  # 关掉之后本地私聊不再落盘/发送，已排队的东西不重放
        if not result['clean']:
            log.warning('服务仍有未退出资源：%s', result)

    @app.get('/api/runtime/status')
    async def runtime_status() -> dict[str, Any]:
        return owner.status()

    # ================================================================ 插件
    # 固定路由在 SPA 之前；不缓存 mount，两个控制 API 都读取同一当前注册表。
    @app.api_route("/plugins", methods=["GET", "HEAD"])
    @app.api_route("/plugins/{path:path}", methods=["GET", "HEAD"])
    async def plugin_page(request: Request, path: str = "") -> Any:
        from .. import plugins
        from starlette.concurrency import run_in_threadpool

        parts = path.split("/", 3)
        if len(parts) < 3 or parts[1] != "ui":
            raise HTTPException(404, "没有这个插件页")
        directory = await run_in_threadpool(plugins.page_target, parts[0], parts[2])
        if directory is None:
            raise HTTPException(404, "插件页未启用或不可用")
        try:
            static = StaticFiles(directory=str(directory), html=True, follow_symlink=False)
            response = await static.get_response(parts[3] if len(parts) == 4 else ".", request.scope)
            # 不让浏览器缓存使停用/重载后看似仍可访问旧页面。
            response.headers["Cache-Control"] = "no-store"
            return response
        except HTTPException:
            raise
        except Exception as exc:
            from starlette.exceptions import HTTPException as StarletteHTTPException
            if isinstance(exc, StarletteHTTPException):
                raise
            log.warning("插件页不可用 %s: %s", path, exc)
            raise HTTPException(404, "插件页不可用") from exc

    @app.get("/api/zb/plugins")
    def plugins_list() -> dict[str, Any]:
        from .. import plugins
        from ..tools import REGISTRY_LOCK

        with REGISTRY_LOCK:
            plugin_rows = plugins.rows()
            loaded = plugins.loaded_ids()
        return _ok(插件=plugin_rows, 总数=len(plugin_rows), 装着的=loaded)

    @app.get("/api/zb/plugin-settings/{pid}")
    def plugin_settings_get(pid: str) -> dict[str, Any]:
        from .. import plugins
        try:
            return plugins.plugin_settings(pid)
        except RuntimeError:
            raise HTTPException(409, "插件未启用、不支持设置或正在启停，请稍后重试") from None
        except Exception:
            raise HTTPException(400, "插件设置读取失败") from None

    @app.post("/api/zb/plugin-settings/{pid}")
    def plugin_settings_save(pid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from .. import plugins
        try:
            result = plugins.plugin_settings(pid, payload)
            if pid == "org.zhuniao.image-generation" and result.get("error_code") == "lora_revision_conflict":
                return JSONResponse({"detail": "LoRA清单已更改，请刷新后重试"}, status_code=409)
            return result
        except RuntimeError:
            raise HTTPException(409, "插件未启用、不支持设置或正在启停，请稍后重试") from None
        except Exception:
            raise HTTPException(400, "插件设置保存失败，请检查输入") from None

    @app.post("/api/zb/image-loras/install")
    async def image_loras_install(request: Request, filename: str = ""):
        from .image_loras import install
        return await install(request, filename)

    @app.post("/api/zb/plugins/{pid}/{action}")
    def plugins_action(pid: str, action: str) -> dict[str, Any]:
        from .. import plugins

        try:
            if action == "重载":
                return _ok(结果=plugins.reload(pid))
            if action == "装上":
                return _ok(结果=plugins.set_enabled(pid, True))
            if action == "停用":
                return _ok(结果=plugins.set_enabled(pid, False))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        raise HTTPException(400, f"不认识的动作：{action}（可用：装上/停用/重载）")

    @app.get("/api/zb/subagents")
    def subagents_list() -> dict[str, Any]:
        """分身（子智能体）最近干过的活——org.zhuniao.subagent 写到 jobs 表，这里读出来。"""

        from ..db import rows

        got = rows(
            "SELECT jid, task, status, result, rounds, seconds, ts_ms FROM jobs "
            "WHERE engine='subagent' ORDER BY id DESC LIMIT 12"
        )
        return _ok(
            活=[
                {
                    "jid": r["jid"],
                    "任务": r["task"],
                    "状态": r["status"],
                    "结论": r["result"],
                    "轮数": r["rounds"],
                    "用时秒": r["seconds"],
                    "ts_ms": r["ts_ms"],
                }
                for r in got
            ],
            总数=len(got),
        )


    # ================================================================ 系统
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        """体检：她能不能动，一眼看出来。"""

        from .. import schedule

        db = db_info()
        return {
            "ok": True,
            "版本": VERSION,
            "时间": ts_text(now_ms(), with_seconds=True),
            "数据库": db,
            "模型": _safe(llm.health),
            "署理": schedule.status(),
            "QQ": _safe(qq.status) if qq_enabled else {"在线": False, "说明": "QQ 未启用"},
                "表情包": faces.stats(),
        "知识库": _safe(lambda: __import__("zhuniao.corpus", fromlist=["kb_stats"]).kb_stats()["总数"]),
            "工具数": _safe(lambda: __import__("zhuniao.tools", fromlist=["count"]).count()),
            "界面文件": (get_paths().ui_dir / "index.html").exists(),
        }

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        """概览（界面首页）。"""

        snap = advisor.snapshot()
        snap["最近七天"] = stat_snapshot(7)
        snap["人格"] = persona.persona_snapshot().get("摘要", "")
        snap["人物"] = people.roster(limit=8, compact=True)
        snap["活"] = tasks.listing(limit=5)
        return snap

    @app.get("/api/config")
    def read_config() -> dict[str, Any]:
        return _mask(get_config())

    @app.post("/api/config")
    def write_config(changes: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            new = patch_config(changes)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log.info("改配置：%s", ", ".join(changes))
        return {"ok": True, "改了": list(changes), "配置": _mask(new)}

    @app.get("/api/tools")
    def tools_list() -> dict[str, Any]:
        from .. import tools as toolbox

        snapshot = toolbox.tool_snapshot()
        groups: dict[str, list[str]] = {}
        for spec in snapshot.values():
            groups.setdefault(spec.scope, []).append(spec.name)
        return {
            "总数": len(snapshot),
            "分组": {key: sorted(value) for key, value in groups.items()},
            "清单": [
                {
                    "名字": s.name,
                    "说明": s.description,
                    "分组": s.scope,
                    "参数": [
                        {"名字": p.name, "类型": p.type, "说明": p.description, "必填": p.required,
                         "默认": p.default, "允许空串": p.allow_empty}
                        for p in s.params
                    ],
                    "危险": bool(getattr(s, "danger", False)),
                }
                for s in sorted(snapshot.values(), key=lambda x: (x.scope, x.name))
            ],
        }

    @app.post("/api/tools/call")
    def tools_call(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from .. import tools as toolbox

        name = str(payload.get("名字") or payload.get("name") or "")
        args = payload.get("参数") or payload.get("args") or {}
        where = str(payload.get("会话") or payload.get("where") or "")
        if not name:
            raise HTTPException(status_code=400, detail="没给工具名")
        return toolbox.call_tool(name, args, context=management_context(where, tool=name))

    @app.get("/api/logs")
    def logs(lines: int = Query(200, ge=1, le=2000), name: str = "") -> dict[str, Any]:
        return {"行": tail(lines, name=name)}

    @app.post("/api/test/llm")
    def test_llm() -> dict[str, Any]:
        return _safe(llm.health)

    # ============================================================ 对话/调试
    @app.get("/api/chats")
    def chats(limit: int = 50) -> dict[str, Any]:
        return {
            "会话": rows(
                "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.where_key=c.where_key) AS 实际条数 "
                "FROM chats c ORDER BY last_ms DESC LIMIT ?",
                (int(limit),),
            )
        }

    @app.get("/api/messages")
    def messages(
        where: str = Query(..., description="会话键，例如 private:123 或 group:456"),
        limit: int = Query(80, ge=1, le=500),
        before_ms: int = 0,
    ) -> dict[str, Any]:
        if before_ms:
            got = rows(
                "SELECT * FROM messages WHERE where_key=? AND ts_ms<? ORDER BY ts_ms DESC LIMIT ?",
                (where, int(before_ms), int(limit)),
            )
        else:
            got = rows(
                "SELECT * FROM messages WHERE where_key=? ORDER BY ts_ms DESC LIMIT ?",
                (where, int(limit)),
            )
        got.reverse()
        for m in got:
            m["时间"] = ts_text(int(m["ts_ms"]), with_seconds=True)
        return {"消息": got}

    @app.post("/api/say")
    def say(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """从界面让她说一句话（直接发，不再经内圈信箱）。"""

        from ..loop import speak_sync

        where = str(payload.get("where") or "")
        text = str(payload.get("text") or "")
        if not where or not text.strip():
            raise HTTPException(status_code=400, detail="缺 where 或 text")
        sent = speak_sync(where, text)
        return sent.receipt()

    @app.post("/api/talk")
    def talk(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """界面里直接跟她说一句（不经过 QQ）：验证她的脑子和工具。"""

        text = str(payload.get("text") or "")
        where = str(payload.get("where") or "web:console")
        if not text:
            raise HTTPException(status_code=400, detail="没说话")
        from .manual import current_manual_owner
        thought = current_manual_owner().turn_loop.main_runtime.submit_wait_sync(
            text, context=management_context(where), tools=bool(payload.get("tools", True)))
        return {
            "ok": thought.ok,
            "她说": thought.text,
            "用了工具": [
                {"名字": c.get("name"), "参数": c.get("args"), "成不成": c.get("ok"), "结果": c.get("text")}
                for c in thought.calls
            ],
            "轮数": thought.rounds,
            "错误": thought.error,
        }

    @app.get("/api/history")
    def history(where: str = "web:console", limit: int = 40) -> dict[str, Any]:
        got = memory.recent_turns(where, limit=limit)
        return {"对话": [{"我": t.get("text"), "她": t.get("reply"), "时间": ts_text(int(t.get("ts_ms", 0)))} for t in got]}

    # ================================================================ 人物
    @app.get("/api/people")
    def people_list(limit: int = 200) -> dict[str, Any]:
        return {"人物": people.roster(limit=limit), "统计": people.people_stats()}

    @app.get("/api/people/{uid}")
    def people_one(uid: str) -> dict[str, Any]:
        p = people.get(uid)
        if not p:
            raise HTTPException(status_code=404, detail=f"不认识 {uid}")
        return {
            "档案": p,
            "称呼": people.display_name(p, uid),
            "简介": people.describe(uid),
            **({} if people.legacy_retired() else {"印象": memory.impressions_of(uid, limit=30)}),
            "聊过": rows(
                "SELECT ts_ms, where_key, text FROM messages WHERE who_id=? ORDER BY ts_ms DESC LIMIT 30", (uid,)
            ),
        }

    @app.post("/api/people/{uid}")
    def people_update(uid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if {"特点", "事实", "话题", "待办"}.intersection(payload):
            people.require_legacy()
        if payload.get("称呼"):
            people.set_call_name(uid, str(payload["称呼"]))
        if payload.get("关系"):
            people.set_relation(uid, str(payload["关系"]))
        if payload.get("备注") is not None:
            people.set_note(uid, str(payload["备注"]))
        for key, fn in (("特点", people.add_trait), ("事实", people.add_fact), ("话题", people.add_topic), ("待办", people.add_pending)):
            if payload.get(key):
                fn(uid, str(payload[key]))
        if payload.get("主人"):
            people.set_master(uid, str(payload.get("名字") or uid))
        return {"ok": True, "档案": people.get(uid)}

    @app.get("/api/people/pending/list")
    def people_pending(limit: int = 50) -> dict[str, Any]:
        people.require_legacy()
        return {"待办": people.pending_all(limit=limit)}

    # ================================================================ 记忆
    @app.get("/api/memories")
    def memories(kind: str = "", where: str = "", limit: int = 100) -> dict[str, Any]:
        sql = "SELECT * FROM memories WHERE 1=1"
        args: list[Any] = []
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if where:
            sql += " AND (where_key=? OR where_key='')"
            args.append(where)
        sql += " ORDER BY ts_ms DESC LIMIT ?"
        args.append(int(limit))
        got = rows(sql, tuple(args))
        for m in got:
            m["时间"] = ts_text(int(m["ts_ms"]))
        return {"记忆": got, "统计": memory.memory_stats()}

    @app.post("/api/memories")
    def memory_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """手动塞一条记忆（主人手把手教她）。"""

        content = str(payload.get("内容") or payload.get("text") or "")
        if not content:
            raise HTTPException(status_code=400, detail="没内容")
        rid = memory.remember(
            content,
            kind=str(payload.get("类型") or memory.LONG),
            where_key=str(payload.get("会话") or ""),
            importance=int(payload.get("重要度") or 3),
            source="界面手写",
        )
        return {"ok": True, "id": rid}

    @app.get("/api/corpus")
    def corpus_list(section: str = "", limit: int = 100) -> dict[str, Any]:
        return {"语料": corpus.listing(section=section, limit=limit), "统计": corpus.stats()}

    @app.post("/api/corpus")
    def corpus_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        ok = corpus.keep(
            str(payload.get("内容") or ""),
            section=str(payload.get("分栏") or "杂"),
            topic=str(payload.get("主题") or ""),
            source=str(payload.get("来源") or "界面"),
        )
        return {"ok": bool(ok)}

    @app.get("/api/impressions")
    def impressions(who: str = "", limit: int = 100) -> dict[str, Any]:
        people.require_legacy()
        got = memory.impressions_of(who, limit=limit) if who else memory.recent_impressions(limit=limit)
        return {"印象": got}

    @app.get("/api/memory/quality")
    def memory_quality() -> dict[str, Any]:
        """账本体检：重复印象、过期短期、占位名字、没看过的表情包。"""

        return {"体检": memory.quality_report(), "统计": memory.memory_stats()}

    @app.post("/api/memory/tidy")
    def memory_tidy(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """收拾账本（合并重复印象 / 清过期短期 / 抹占位名字）。默认只看不动。"""

        dry = bool(payload.get("dry_run", payload.get("只看", True)))
        got = memory.tidy(dry_run=dry)
        return {"ok": True, "结果": got, "体检": memory.quality_report()}

    @app.post("/api/impressions")
    def impression_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from ..profile_entries import validate_section
        people.require_legacy()
        try:
            section = validate_section(payload.get("栏目"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rid = memory.add_impression(
            str(payload.get("谁") or ""), str(payload.get("印象") or ""),
            nickname=str(payload.get("昵称") or ""), section=section,
        )
        return {"ok": bool(rid), "id": rid}
    @app.get("/api/diary")
    def diary_list(limit: int = 50) -> dict[str, Any]:
        return {"日记": diary_mod.listing(limit=limit)}

    @app.get("/api/knowledge")
    def knowledge_list(limit: int = 100) -> dict[str, Any]:
        return {"知识": corpus.knowledge_list(limit=limit)}

    @app.get("/api/experience")
    def experience_list(limit: int = 50) -> dict[str, Any]:
        return {"经验": corpus.experiences(limit=limit)}

    # ============================================================ 表情包/图库
    @app.get("/api/faces")
    def faces_list(status: str = "", limit: int = 200) -> dict[str, Any]:
        return {"表情包": faces.library(status=status, limit=limit), "统计": faces.stats()}

    @app.post("/api/faces/collect")
    def faces_collect(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """扫目录收表情包（默认收 MaiBot 的表情包目录和竹鸟素材目录）。"""

        from .. import tools as toolbox

        got = toolbox.call_tool("collect_faces", {"目录": str(payload.get("目录") or "")}, context=management_context(tool="collect_faces"))
        return got

    @app.get("/api/faces/{fid}/file")
    def faces_file(fid: int) -> Any:
        """把表情包文件本身发给界面（她挑中的图长什么样，看得见）。"""

        got = one("SELECT local_file FROM faces WHERE id=?", (int(fid),))
        path = media_file(get_paths().faces_dir, str((got or {}).get("local_file") or ""))
        return _file_or_404(str(path), "表情包")

    @app.post("/api/faces/{fid}/score")
    def faces_score(fid: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        faces.set_score(int(fid), float(payload.get("分数") or 0), note=str(payload.get("理由") or ""))
        return {"ok": True}

    @app.get("/api/gallery")
    def gallery_list(limit: int = 100) -> dict[str, Any]:
        return {"图库": gallery.listing(limit=limit), "统计": gallery.stats()}

    # ============================================================ 三条线
    @app.get("/api/qq")
    def qq_wire() -> dict[str, Any]:
        """QQ 专线状态：网关在不在、登的是谁、好友/群多少、能调多少接口。"""

        if not qq_enabled:
            return {"QQ": {"在线": False, "号": "—", "昵称": "", "好友": 0, "群": 0,
                           "接口数": 0, "网关": "", "说明": "QQ 未启用"}}
        from ..tools import qq as qq_mod

        info = qq_mod._llbot("get_login_info", {}) or {}
        uid = str(info.get("user_id") or "")
        online = bool(uid and uid != "0")
        friends = qq_mod._llbot("get_friend_list", {}) or []
        groups = qq_mod._llbot("get_group_list", {}) or []
        return {
            "QQ": {
                "在线": online,
                "号": uid or "—",
                "昵称": str(info.get("nickname") or ""),
                "好友": len(friends) if isinstance(friends, list) else 0,
                "群": len(groups) if isinstance(groups, list) else 0,
                "接口数": len(qq_mod.API_NAMES) if hasattr(qq_mod, "API_NAMES") else 0,
                "网关": qq.http_base(),
                "说明": "" if online else "网关不通，或小号还没登录/加载（去 SnowLuma 管理端看小号登录与加载状态）",
            }
        }

    @app.get("/api/dsh")
    def dsh_wire() -> dict[str, Any]:
        """DSH 接线员已退役：不再拉起帮手进程，也不再转发任何任务。"""

        raise HTTPException(status_code=410, detail="DSH 接线员已退役，请使用原生任务与子代理。")

    @app.get("/api/gallery/{gid}/file")
    def gallery_file(gid: int) -> Any:
        got = one("SELECT file FROM gallery WHERE id=?", (int(gid),))
        path = str(media_file(get_paths().gallery_dir, str((got or {}).get("file") or "")))
        return _file_or_404(path, "图库")

    # ================================================================ 任务
    @app.get("/api/tasks")
    def tasks_list(status: str = "", limit: int = 50) -> dict[str, Any]:
        return {"活": tasks.listing(status=status, limit=limit), "统计": tasks.stats()}

    @app.post("/api/tasks")
    def tasks_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        ok, why = tasks.can_open()
        if not ok and not payload.get("强制"):
            raise HTTPException(status_code=400, detail=why)
        got = tasks.create(
            str(payload.get("目标") or ""),
            next_step=str(payload.get("下一步") or ""),
            where_key=str(payload.get("会话") or ""),
            who=str(payload.get("谁") or ""),
            priority=int(payload.get("优先") or 0),
            engine=str(payload.get("引擎") or "自己"),
            allow_over=bool(payload.get("强制")),
        )
        if not got.get("ok"):
            raise HTTPException(status_code=400, detail=str(got.get("为什么") or "创建任务失败"))
        return {"ok": True, "活": got}

    @app.get("/api/tasks/{tid}")
    def tasks_one(tid: str) -> dict[str, Any]:
        t = tasks.get(tid)
        if not t:
            raise HTTPException(status_code=404, detail=f"没有这个活：{tid}")
        return {"活": t, "步骤": tasks.steps_of(tid), "简报": tasks.brief(tid)}

    @app.post("/api/tasks/{tid}/run")
    async def tasks_run(tid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        import asyncio

        from .. import runner

        steps = int(payload.get("步数") or get_config().get("task_max_steps", 6))
        return await run_manual_sync(runner.run, tid, max_steps=steps, source="界面")

    @app.post("/api/tasks/{tid}/finish")
    def tasks_finish(tid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        got = tasks.finish(tid, str(payload.get("结果") or "界面点了完成"))
        return {"ok": got["ok"], "活": got}

    @app.post("/api/tasks/{tid}/give_up")
    def tasks_giveup(tid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        got = tasks.give_up(tid, str(payload.get("原因") or "界面点了放弃"))
        return {"ok": got["ok"], "活": got}

    @app.post("/api/tasks/{tid}/self_continue")
    def tasks_self_continue(tid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        tasks.set_self_continue(tid, bool(payload.get("开关", True)))
        got = tasks.get(tid)
        if got is None:
            return {"ok": False, "活": None, "为什么": "没有这个活"}
        return {"ok": True, "活": got}

    # ================================================================ 署理
    @app.get("/api/worker")
    def worker_status() -> dict[str, Any]:
        from .. import schedule

        return schedule.status()

    @app.post("/api/worker/tick")
    async def worker_tick(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        import asyncio

        from .. import schedule

        return await run_manual_sync(schedule.tick, heavy=bool(payload.get("重活", True)))

    @app.post("/api/study")
    async def study_now(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Manual daily run; reject legacy scope fields rather than widening them."""
        from .. import study as study_mod

        return await run_manual_sync(study_mod.manual, payload)

    @app.get("/api/study/report")
    def study_report() -> dict[str, Any]:
        from .. import study as study_mod

        return study_mod.report()

    # ============================================================ 人格/规矩
    @app.get("/api/persona")
    def persona_get() -> dict[str, Any]:
        return {
            "人设": persona.persona_text(),
            "规矩文件": persona.rules_text(),
            "库里的规矩": [dict(r) for r in persona.active_rules()],
            "快照": persona.persona_snapshot(),
        }

    @app.post("/api/persona")
    def persona_set(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if "人设" in payload:
            persona.save_persona(str(payload["人设"]))
        if "规矩" in payload:
            persona.save_rules(str(payload["规矩"]))
        return {"ok": True, "快照": persona.persona_snapshot()}

    @app.post("/api/rules")
    def rules_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        rid = persona.add_rule(str(payload.get("规矩") or ""), kind=str(payload.get("类型") or "约定"), source="界面")
        return {"ok": bool(rid), "id": rid}

    # ================================================================ 竹鸟软件（app\web）
    # 软件的接口一律在 /api/zb 下；页面本身是 React 构建产物（app\web\dist）。
    from .zb import router as zb_router

    app.include_router(zb_router)

    # 自由活动（状态/开始/停止）与个人笔记（另一路的 activity_notes）：都是 /api/zb 下的独立 router。
    # 路由在 include_router 时才按最终 path 重新分类，所以要在 route_class = ManualRoute 之后挂。
    from .free_activity_api import router as free_activity_router

    app.include_router(free_activity_router)
    from .activity_notes_api import router as activity_notes_router

    app.include_router(activity_notes_router)
    from .intentions_api import router as intentions_router

    app.include_router(intentions_router)
    from .observations_api import router as observations_router

    app.include_router(observations_router)
    from .skills_api import router as skills_router

    app.include_router(skills_router)
    from .method_guides_api import router as method_guides_router

    app.include_router(method_guides_router)
    from .browser_api import router as browser_router

    app.include_router(browser_router)
    from .spaces_api import router as spaces_router

    app.include_router(spaces_router)
    from .planner_api import router as planner_router

    app.include_router(planner_router)

    # 工作现场：只读真实事件流，以及沿 ManualRoute 准入的授权/开始/撤销/停止管理入口。
    from .work_scene_api import router as work_scene_router

    app.include_router(work_scene_router)

    # 本地私聊：只有本机桌面入口，where 固定 local:desktop；消息入同一个 loop。
    from .private_chat_api import router as private_chat_router

    app.include_router(private_chat_router)

    web_dist = get_paths().web_dir / "dist"
    legacy_ui = get_paths().ui_dir
    if (legacy_ui / "index.html").exists():
        # 老驾驶舱留着当备份；html=True 才会在 /ui/ 上直接给 index.html
        app.mount("/ui", StaticFiles(directory=str(legacy_ui), html=True), name="ui")

    if (web_dist / "index.html").exists():
        assets = web_dist / "assets"
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/")
        def index() -> Any:
            return FileResponse(str(web_dist / "index.html"))

        @app.get("/zbird.svg")
        def icon() -> Any:
            svg = web_dist / "zbird.svg"
            if svg.exists():
                return FileResponse(str(svg))
            raise HTTPException(status_code=404, detail="图标没了")

        @app.get("/{path:path}")
        def spa(path: str) -> Any:
            """前端路由兜底：不认识的路径给 index.html（刷新不 404）；但要文件的（带后缀）就老实 404。"""
            candidate = web_dist / path
            if candidate.is_file():
                return FileResponse(str(candidate))
            if path.startswith("api/"):
                raise HTTPException(status_code=404, detail=f"没有这个接口：/{path}")
            if "." in path.rsplit("/", 1)[-1]:
                raise HTTPException(status_code=404, detail=f"没有这个文件：/{path}")
            return FileResponse(str(web_dist / "index.html"))

    elif (legacy_ui / "index.html").exists():

        @app.get("/")
        def index_legacy() -> Any:
            return FileResponse(str(legacy_ui / "index.html"))

    return app


def _safe(fn: Any) -> Any:
    """调一个可能炸的函数，把异常变成字符串（体检页不能因为一项挂掉整页）。"""

    try:
        return fn()
    except Exception as exc:  # pragma: no cover - 只为人看得见
        return {"错误": str(exc)[:300]}


def _file_or_404(path: str, what: str) -> Any:
    """把磁盘上的文件发给界面；不在磁盘上就老实说找不到。"""

    if not path:
        raise HTTPException(status_code=404, detail=f"这条{what}没记文件路径")
    p = Path(path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail=f"{what}文件不在磁盘上：{path}")
    return FileResponse(str(p))


# Offline test tree: no service CLI.

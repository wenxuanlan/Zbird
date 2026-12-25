"""工作现场（统一事件流）接口 + 工作管理入口。

挂在 /api/zb 下，沿 app 现有 /api 鉴权中间件，不另开匿名口：
- GET 纯读：不生成状态、不调模型、不写库（events / runs / authorization 列表）；
- POST 是管理动作（ManualRoute business）：发授权、撤授权、建工作回合、请求停止。

身份只认 persona.master_uid()；请求体里的 owner/uid 一律按未知字段拒绝。
没有主人时管理入口 409，不猜身份、不回退到 QQ 会话。
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import StreamingResponse

from .. import persona, work_authorization, work_events
from .manual import ManualRoute

router = APIRouter(prefix="/api/zb/work-scene", tags=["竹鸟工作现场"], route_class=ManualRoute)

#: 停止只发请求；不声称已停止，更不声称杀掉了子进程/进行中的命令。
STOP_MESSAGE = "已请求停止，进行中的命令需取消或等截止"

_ISSUE_FIELDS = ("session_id", "scope_note", "tools", "expires_ms", "host_full_account_ack")
_REVOKE_FIELDS = ("session_id",)
_CREATE_RUN_FIELDS = ("session_id", "goal", "grant_id", "tid")


def _master() -> str:
    uid = str(persona.master_uid() or "").strip()
    if not uid:
        raise HTTPException(status_code=409, detail="还没有认定主人，工作管理入口不可用")
    return uid


def _body(body: Any, allowed: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    unknown = sorted(set(body) - set(allowed))
    if unknown:
        raise HTTPException(
            status_code=400,
            detail="不认识的字段：" + ", ".join(unknown) + "（身份只认接口鉴权，不接受 owner/uid）",
        )
    return body


def _session(value: Any) -> str:
    # 先 strip 再用同一份规范值：空白前缀不能绕过 QQ 会话键的排除，发 grant 与建回合也用同一串。
    session = value.strip() if isinstance(value, str) else ""
    if not session or len(session) > 128:
        raise HTTPException(status_code=400, detail="session_id 必须是 1..128 字符的工作会话标识")
    if session.startswith(("private:", "group:", "channel:", "discuss:")):
        raise HTTPException(status_code=400, detail="session_id 必须是独立工作会话，不能用 QQ 会话键冒充")
    return session


def _runs() -> Any:
    """工作回合队列由 work_runs 提供；延迟导入，没接线时只影响这几个入口。"""

    try:
        from .. import work_runs
    except ImportError as exc:  # pragma: no cover - 仅在施工中的依赖缺失时出现
        raise HTTPException(status_code=503, detail="工作回合队列还没接线") from exc
    return work_runs


def _mine(runs: Any, master: str) -> list[dict[str, Any]]:
    # 队列的 list_runs 不分 owner，收敛只能在这里做：别人的、没写 owner 的一条都不回。
    return [dict(r) for r in (runs or []) if str((r or {}).get("owner") or "") == master]


def _owned(module: Any, run_id: str, master: str) -> dict[str, Any]:
    """取一条主人名下的回合；别人的按不存在处理，不透露存在性。"""

    run = module.get(run_id)
    if not isinstance(run, dict) or str(run.get("owner") or "") != master:
        raise HTTPException(status_code=403, detail="工作回合不存在或无权访问")
    return run


def _wake() -> None:
    """队列状态变了就唤醒自由活动运行时；只唤醒，不启实例、不杀进程。"""

    from .. import free_activity_runtime

    free_activity_runtime.wake()


@router.get("/context")
def context_get(overview: bool = False) -> dict[str, Any]:
    from .. import work_context
    _master()
    from ..config import get_config
    state = work_context.shared_overview() if overview else work_context.load_shared()
    return {**state, "archive_keep_last": get_config().get("context_archive_keep_last")}


@router.post("/context/clear")
async def context_clear(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from .. import main_runtime, work_context
    from .manual import current_manual_owner, run_manual_sync

    await run_manual_sync(_master)
    _body(body, ("confirm", "expected_revision"))
    revision = body.get("expected_revision")
    if body.get("confirm") is not True or type(revision) is not int or revision < 0:
        raise HTTPException(status_code=400, detail="请确认清空并提供当前上下文版本。")
    runtime = current_manual_owner().turn_loop.main_runtime
    try:
        return await runtime.clear_context(revision)
    except (work_context.Conflict, main_runtime.ContextBusy) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


_ASSOCIATION_TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".csv", ".json", ".log", ".xml", ".yaml", ".yml", ".toml", ".ini",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".sql", ".sh", ".ps1", ".rst",
})
_ASSOCIATION_PREVIEW_MAX = 2 * 1024 * 1024


def _association_metadata(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in (
        "id", "revision", "kind", "term", "aliases", "explanation", "recall_query", "source_path", "anchor",
        "file_size", "file_mtime_ns", "created_ms", "updated_ms",
    )}


def _association_changed(info: dict[str, Any]) -> None:
    record = info.get("record") or {}
    raise HTTPException(status_code=409, detail={
        "status": info.get("status", "changed"),
        "message": "来源文件自建立锚点后已变化。请核对当前版本；只有再次明确打开才会显示它。",
        "association": _association_metadata(record),
        "saved": {key: record.get(key) for key in ("file_size", "file_mtime_ns")},
        "current": info.get("current"),
    })


def _association_open_current(record_id: str, *, accept_changed: bool):
    """Open by stored id only; associations recheck local-file identity before streaming."""
    from .. import associations

    try:
        info = associations.source_snapshot(record_id)
    except associations.NotFound as exc:
        raise HTTPException(status_code=404, detail="没有这条联想词。") from exc
    record = info.get("record") or {}
    if info.get("status") == "unavailable" or not info.get("path"):
        raise HTTPException(status_code=409, detail={
            "status": "unavailable", "message": info.get("detail") or "来源现在不可用。",
            "association": _association_metadata(record),
        })
    changed = info.get("status") == "changed"
    if changed and not accept_changed:
        _association_changed(info)
    try:
        opened, stream = associations.open_source(record_id, accept_changed=accept_changed)
        return opened, stream, changed, dict(info.get("current") or {})
    except associations.SourceChanged as exc:
        raise HTTPException(status_code=409, detail={
            "status": "changed", "message": str(exc),
            "association": _association_metadata(record), "current": info.get("current"),
        }) from exc


@router.get("/context-associations")
def context_associations_get() -> dict[str, Any]:
    """主人只读查看模型维护的联想词目录。"""
    from .. import associations

    _master()
    try:
        records = associations.list_records(limit=500)
    except associations.AssociationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "records": [_association_metadata(record) for record in records]}


@router.get("/context-associations/{association_id}/source")
def context_association_source(association_id: str, accept_changed: bool = Query(False)) -> dict[str, Any]:
    """用户点开词条后，按稳定 id 预览小型纯文本；不接受任意路径。"""
    _master()
    record, stream, changed, current = _association_open_current(association_id, accept_changed=accept_changed)
    try:
        suffix = Path(str(record.get("source_path") or "")).suffix.lower()
        base = {
            "ok": True, "association": _association_metadata(record),
            "changed": changed, "current_version": current, "download": True,
        }
        size = int(current.get("file_size") or 0)
        if suffix not in _ASSOCIATION_TEXT_SUFFIXES or size > _ASSOCIATION_PREVIEW_MAX:
            return {**base, "kind": "download", "message": "该来源不适合在页面内预览；可明确下载为附件。"}
        data = stream.read(_ASSOCIATION_PREVIEW_MAX + 1)
        if len(data) > _ASSOCIATION_PREVIEW_MAX or len(data) != size:
            raise HTTPException(status_code=409, detail="来源文件读取期间发生变化或超出预览上限。")
        try:
            text = data.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError:
            return {**base, "kind": "download", "message": "来源不是 UTF-8 纯文本；可明确下载为附件。"}
        return {**base, "kind": "text", "text": text}
    finally:
        stream.close()


@router.get("/context-associations/{association_id}/source/download")
def context_association_source_download(
    association_id: str, accept_changed: bool = Query(False),
) -> StreamingResponse:
    """只按已保存的词条 id 下载来源；永不 inline 渲染本机 HTML/SVG 等文件。"""
    _master()
    record, stream, changed, current = _association_open_current(association_id, accept_changed=accept_changed)
    filename = Path(str(record.get("source_path") or "source")).name or "source"
    headers = {
        "Content-Disposition": "attachment; filename=source; filename*=UTF-8''" + quote(filename, safe=""),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cache-Control": "no-store",
        "X-ZB-Source-Changed": "true" if changed else "false",
        "X-ZB-Source-Size": str(current.get("file_size", "unknown")),
    }

    def chunks():
        try:
            while True:
                block = stream.read(64 * 1024)
                if not block:
                    break
                yield block
        finally:
            stream.close()

    return StreamingResponse(chunks(), media_type="application/octet-stream", headers=headers)


@router.post("/context/archive-preference")
def context_archive_preference(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from ..config import patch_config
    _master()
    _body(body, ("keep_last",))
    value = body.get("keep_last")
    if type(value) is not int or not 2 <= value <= 200:
        raise HTTPException(status_code=400, detail="keep_last 必须是 2..200 的整数")
    cfg = patch_config({"context_archive_keep_last": value})
    return {"archive_keep_last": cfg.get("context_archive_keep_last")}


@router.post("/context/archive")
def context_archive(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from .. import work_context
    _master()
    _body(body, ("expected_revision", "keep_last", "summary", "operation_id"))
    if not isinstance(body.get("summary", ""), str) or not isinstance(body.get("operation_id", ""), str):
        raise HTTPException(status_code=400, detail="summary 和 operation_id 必须是字符串")
    try:
        return work_context.compress(work_context.SHARED_OWNER, work_context.SHARED_SESSION,
                                     body.get("summary", ""), keep_last=body.get("keep_last"),
                                     expected_revision=body.get("expected_revision"), operation_id=body.get("operation_id", ""))
    except work_context.Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/context-window")
def context_window_set(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from ..config import _CONFIG_LOCK, patch_config
    from .. import context_budget, llm
    _master()
    _body(body, ("window", "expected_route"))
    window = body.get("window")
    if type(window) is not int or window < 0 or window > 100_000_000:
        raise HTTPException(status_code=400, detail="window 必须是 0..100000000 整数，0 表示自动")
    # 和服务商启用共用配置锁：核对、绑定、写入和回执必须针对同一路由。
    with _CONFIG_LOCK:
        effective = llm.settings()
        if "expected_route" in body and body["expected_route"] != context_budget.route_id(effective.base_url, effective.model):
            raise HTTPException(status_code=409, detail="模型或端点已切换，未写入窗口预算。请手动刷新运行设置。")
        try:
            patch_config({"llm_context_window": window,
                          "llm_context_manual_model": effective.model,
                          "llm_context_manual_endpoint": effective.base_url})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return context_budget.current_capacity()


@router.get("/status")
def work_status() -> dict[str, Any]:
    from ..chat_windows import group_outcomes
    from .. import brain, context_budget, free_activity_runtime, host_commands, llm, model_usage
    return {"activity": free_activity_runtime.status_dict(),
            "capacity": context_budget.current_capacity(),
            "metrics": brain.latest_metrics(),
            "group_outcomes": group_outcomes(),
            "model_usage": model_usage.snapshot(),
            "background_commands": host_commands.snapshot()["running"],
            "model_activity": llm.activity_snapshot()}


@router.get("/permissions")
def permissions_get() -> dict[str, Any]:
    from .. import work_grants
    _master()
    return work_grants.status()


@router.get("/events")
def events(
    after: int = Query(0, ge=0, description="只返回 id 大于它的新事件"),
    limit: int = Query(100, ge=1, le=200),
    latest: bool = Query(False, description="true 时只返回最新一页（倒序取 limit 条后按时间正序）"),
) -> dict[str, Any]:
    return work_events.list_events(after=after, limit=limit, latest=latest)


@router.get("/autonomy")
def autonomy(
    intention_id: Annotated[str | None, Query(pattern="^[0-9a-f]{32}$")] = None,
    revision: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
) -> dict[str, Any]:
    """按需读取意向编号目录或单版运行证据，不并入现场轮询。"""
    from .. import autonomy_evidence
    if intention_id is None and revision is not None:
        raise HTTPException(status_code=422, detail="指定版本时请同时提供意向编号")
    result = autonomy_evidence.read(intention_id, revision)
    if result is None:
        raise HTTPException(status_code=404, detail="没有该意向或版本")
    return result


@router.get("/runs")
def runs_list(limit: int = Query(50, ge=1, le=100)) -> dict[str, Any]:
    """只读：只回主人自己的回合；别人的一条都不回。"""

    master = _master()
    got = _runs().list_runs(limit=limit)
    runs = _mine(got, master)
    return {"ok": True, "runs": runs, "total": len(runs)}


@router.get("/runs/{run_id}")
def runs_get(run_id: str) -> dict[str, Any]:
    """只读：主人可查自己名下任意回合；别人的回合按不存在处理。"""

    master = _master()
    run = _owned(_runs(), run_id, master)
    return {"ok": True, "run": run}


@router.get("/authorization")
def authorization_list(
    session_id: str = Query(..., description="工作会话标识"),
) -> dict[str, Any]:
    """只读：只列同一主人 + 同一工作会话的授权，绝不创建任何状态。"""

    master = _master()
    session = _session(session_id)
    grants = work_authorization.list_grants(master, session)
    return {"ok": True, "session_id": session, "grants": grants, "total": len(grants)}


@router.post("/authorization")
def authorization_issue(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """发一条工作授权；字段严格透传给 work_authorization.issue，不做推断/补默认。"""

    master = _master()
    body = _body(body, _ISSUE_FIELDS)
    session = _session(body.get("session_id"))
    try:
        grant = work_authorization.issue(
            owner=master,
            session_id=session,
            scope_note=body.get("scope_note"),
            tools=body.get("tools"),
            expires_ms=body.get("expires_ms"),
            host_full_account_ack=body.get("host_full_account_ack", False),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "grant": grant}


@router.post("/authorization/{grant_id}/revoke")
def authorization_revoke(grant_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """撤销授权；先按同 owner + session 核验，错身份不改记录也不透露存在性。"""

    master = _master()
    body = _body(body, _REVOKE_FIELDS)
    session = _session(body.get("session_id"))
    try:
        grant = work_authorization.revoke(grant_id, owner=master, session_id=session)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True, "grant": grant}


@router.post("/runs")
def runs_create(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """建一个工作回合；owner/session 只由接口身份决定，队列自己再核验一遍。"""

    master = _master()
    body = _body(body, _CREATE_RUN_FIELDS)
    session = _session(body.get("session_id"))
    goal = body.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise HTTPException(status_code=400, detail="goal 必须是非空文字")
    grant_id = body.get("grant_id")
    tid = body.get("tid", "")
    if not isinstance(tid, str):
        raise HTTPException(status_code=400, detail="tid 必须是字符串")
    try:
        run = _runs().enqueue(owner=master, session_id=session, goal=goal, grant_id=grant_id, tid=tid)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _wake()
    return {"ok": True, "run": run}


@router.post("/runs/{run_id}/steer")
def runs_steer(run_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from .. import free_activity_runtime
    master = _master()
    _body(body, ("message",))
    _owned(_runs(), run_id, master)
    runtime = free_activity_runtime.get_runtime()
    if runtime is None:
        raise HTTPException(status_code=503, detail="工作运行时未启用，不会自动启动")
    try:
        receipt = runtime.steer_work(run_id, master, body.get("message"))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "run_id": run_id, "receipt": receipt}


@router.get("/runs/{run_id}/steer")
def runs_steer_get(run_id: str) -> dict[str, Any]:
    from .. import free_activity_runtime
    master = _master()
    _owned(_runs(), run_id, master)
    runtime = free_activity_runtime.get_runtime()
    if runtime is None:
        return dict(ok=True, run_id=run_id, active=False, receipts=[], limit=64, retention="unavailable")
    try:
        return runtime.work_steer_status(run_id, master)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/runs/{run_id}/stop")
def runs_stop(run_id: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """请求停下：先按 owner 核验，再让队列停 + 唤醒自由活动运行时（不启新实例、不杀进程）。"""

    master = _master()
    _body(body, ())
    module = _runs()
    _owned(module, run_id, master)
    try:
        run = module.stop(run_id)
    except (KeyError, PermissionError) as exc:
        raise HTTPException(status_code=403, detail="工作回合不存在或无权停止") from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _wake()
    return {"ok": True, "run": run, "message": STOP_MESSAGE, "stopped": False}

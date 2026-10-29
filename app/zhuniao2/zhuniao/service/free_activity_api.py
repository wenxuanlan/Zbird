"""自由活动的 HTTP 入口。

GET /api/zb/free-activity/status 只读（不启动模型、不创建运行时）；
POST start / stop 是管理动作，走 ManualRoute 的 business 登记：服务正在关时会 503，
鉴权靠接口层的 webapi_token，不认 JSON 里写的 uid。
"""

from __future__ import annotations

from typing import Any

from fastapi import Body, APIRouter, HTTPException

from .. import free_activity_runtime
from .manual import ManualRoute
from .work_scene_api import _body, _master

# route_class 必须在 APIRouter 上：app.router.route_class 对 include_router 不生效
# （include 沿源 route 的类型重建路由），裸 APIRouter 挂上来就永远不走准入。
router = APIRouter(prefix="/api/zb/free-activity", tags=["竹鸟自由活动"], route_class=ManualRoute)


@router.get("/status")
def free_activity_status() -> dict[str, Any]:
    return free_activity_runtime.status_dict()


@router.post("/start")
def free_activity_start(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    owner = _master()
    _body(body, ("minutes", "goal"))
    raw = body.get("minutes")
    if type(raw) is bool or not isinstance(raw, int):
        raise HTTPException(status_code=400, detail="minutes 必须是正整数分钟（布尔/小数/文字都不认）")
    if raw <= 0:
        raise HTTPException(status_code=400, detail="minutes 必须大于 0")
    goal = body.get("goal") or ""
    if not isinstance(goal, str):
        raise HTTPException(status_code=400, detail="goal 必须是文字")
    result = free_activity_runtime.grant_trusted(raw, owner=owner, session="management:free-activity",
                                                   goal=goal.strip(), source="api")
    if not result.get("ok"):
        # 总开关没开 / 时长超上限都是明确的“现在不能开”，不是服务器故障。
        raise HTTPException(status_code=409, detail=str(result.get("为什么") or "现在开不了自由活动"))
    free_activity_runtime.wake()
    return {"ok": True, **result, "status_now": free_activity_runtime.status_dict()}


@router.post("/confirm-unknown")
def free_activity_confirm_unknown(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _master()
    _body(body, ("confirm",))
    if body.get("confirm") is not True:
        raise HTTPException(status_code=400, detail="必须明确 confirm: true，表示已人工核对未知结果")
    result = free_activity_runtime.confirm_unknown(source="api", confirmed=True)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=str(result.get("为什么") or result.get("status") or "当前不能确认"))
    return {**result, "status_now": free_activity_runtime.status_dict()}


@router.post("/resume")
def free_activity_resume(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    _master()
    _body(body, ())
    result = free_activity_runtime.resume_now(source="api")
    return {"ok": True, **result, "status_now": free_activity_runtime.status_dict()}


@router.post("/stop")
def free_activity_stop(body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    _master()
    _body(body, ("reason",))
    if "reason" in body and not isinstance(body["reason"], str):
        raise HTTPException(status_code=400, detail="reason 必须是文字")
    result = free_activity_runtime.stop_now(source="api", reason=body.get("reason") or "界面停止")
    free_activity_runtime.wake()
    return {"ok": True, **result, "status_now": free_activity_runtime.status_dict()}

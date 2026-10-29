"""两面镜子之外的两类个人笔记：网上冲浪见闻 / 自己的回忆。

接口独立挂在 /api/zb/activity-notes 下；鉴权沿用 app 现有的 /api 中间件，
这里不另开免鉴权 app，也不从界面里绕过工具去碰旧记忆。

写端点只走 zhuniao.activity_notes 的信任边界校验：kind 精确、id 正整数、
长度/条数/URL 方案都查，非法 422，不存在 404。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from .. import activity_notes
from .manual import ManualRoute

# 写端点同样是管理入口：route_class 必须挂在这里（app.router.route_class 对 include 无效），
# 并在 manual.BUSINESS_ROUTES 里登记最终 path，服务关停时统一 503。
router = APIRouter(prefix="/api/zb/activity-notes", tags=["竹鸟个人笔记"], route_class=ManualRoute)


def _sources(value: Any) -> Any:
    return () if value is None else value


@router.get("")
def list_notes(
    kind: str = Query(..., description="surf=网上冲浪见闻，self=自己的回忆"),
    keyword: str = Query("", description="按标题/内容搜"),
    limit: int = Query(100, ge=1, le=300),
) -> dict[str, Any]:
    try:
        items = activity_notes.listing(kind, keyword=keyword, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"ok": True, "items": items}


@router.post("")
def create_note(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        note_id = activity_notes.write(
            body.get("kind"), body.get("title", ""), body.get("content"), sources=_sources(body.get("sources"))
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"ok": True, "id": note_id}


@router.put("/{note_id}")
def edit_note(note_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        ok = activity_notes.update(
            note_id, body.get("kind"), body.get("title", ""), body.get("content"), sources=_sources(body.get("sources"))
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if not ok:
        raise HTTPException(status_code=404, detail="没有这条笔记")
    return {"ok": True, "id": note_id}


@router.delete("/{note_id}")
def delete_note(note_id: int, kind: str = Query(...)) -> dict[str, Any]:
    try:
        ok = activity_notes.forget(note_id, kind)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if not ok:
        raise HTTPException(status_code=404, detail="没有这条笔记")
    return {"ok": True, "id": note_id}

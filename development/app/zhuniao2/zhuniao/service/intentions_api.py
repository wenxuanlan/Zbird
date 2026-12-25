"""管理端与模型共用意向版本；只有写操作需要手动准入。"""

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from .. import continuity, intentions
from .manual import ManualRoute


router = APIRouter(prefix="/api/zb/intentions", tags=["竹鸟意向"], route_class=ManualRoute)


@router.get("")
def list_intentions(state: str = "", cursor: str = "", limit: int = 20):
    try:
        return intentions.listing(state=state, cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/continuity")
def read_continuity(limit: int = Query(6, ge=1, le=20)):
    return continuity.read(limit)


@router.get("/{id}")
def read_intention(id: str, history: bool = False):
    try:
        result = intentions.get(id, history=history)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="没有这条意向")
    return result


@router.post("")
def save_intention(body: dict[str, Any]):
    if body.keys() != {"record", "expected_revision"}:
        raise HTTPException(status_code=422, detail="请只提供 record 和 expected_revision")
    try:
        result = intentions.save(body["record"], expected_revision=body["expected_revision"], source="management")
    except ValueError as exc:
        # 保存使用单一事务；仅在失败后区分不存在和字段错误。
        key = body["record"].get("id") if isinstance(body["record"], dict) else None
        if isinstance(key, str) and key.strip() and intentions.get(key) is None:
            raise HTTPException(status_code=404, detail="没有这条意向") from None
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result.get("conflict"):
        return JSONResponse({"detail": "意向已被修改，请重读最新版本后再编辑。", **result}, status_code=409)
    return result

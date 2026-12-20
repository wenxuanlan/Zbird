"""管理端直接读写规范方法，修订与恢复默认都需核对版本。"""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from .. import method_guides
from .manual import ManualRoute


router = APIRouter(prefix="/api/zb/method-guides", tags=["规范方法"], route_class=ManualRoute)


@router.get("")
def list_methods():
    try:
        return {"items": method_guides.catalog()}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/{name}")
def read_method(name: str, version: str = ""):
    try:
        row = method_guides.read_guide(name, version=version)
        return {**row, "history": method_guides.history(name)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("")
def save_method(body: dict[str, Any]):
    reset = body.get("reset", False)
    if (body.keys() - {"name", "text", "expected_version", "reset"} or type(reset) is not bool
            or not isinstance(body.get("name"), str) or not isinstance(body.get("expected_version"), str)
            or not isinstance(body.get("text", "" if reset else None), str)):
        raise HTTPException(status_code=422, detail="请提供方法名、正文和原版本号，或指定恢复默认。")
    try:
        result = method_guides.save_guide(body["name"], body.get("text", ""),
                                          expected_version=body["expected_version"], reset=reset)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result.get("conflict"):
        return JSONResponse({"detail": "规范方法已更新，请重读后再编辑。", **result}, status_code=409)
    return result

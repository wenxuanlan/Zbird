"""管理端读写同一份观察规则；写操作沿用手动准入和规则版本检查。"""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from .. import observations
from .manual import ManualRoute


router = APIRouter(prefix="/api/zb/observations", tags=["竹鸟观察"], route_class=ManualRoute)


@router.get("")
def list_observations(id: str = ""):
    return {"items": observations.listing(id=id)}


@router.get("/{observation_id}")
def read_observation(observation_id: str):
    try:
        row = observations.get(observation_id)
        if row is None:
            raise HTTPException(status_code=404, detail="没有这项观察")
        return {**row, "runs": observations.runs(observation_id)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/{observation_id}/runs/{run_id}")
def read_run(observation_id: str, run_id: str):
    """只在展开时读当次保存的材料，不再访问来源，也不用今天的基线代替。"""
    try:
        row = observations.get_run(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if row is None or row["observation_id"] != observation_id:
        raise HTTPException(status_code=404, detail="这项观察没有这次记录")
    return {key: row[key] for key in (
        "observation_id", "run_id", "rule_revision", "id", "revision", "condition_id",
        "status", "finished_ms", "source_ref", "value", "diff", "error",
    )}


@router.post("")
def save_observation(body: dict[str, Any]):
    if body.keys() != {"rule", "expected_revision"}:
        raise HTTPException(status_code=422, detail="请只提供 rule 和 expected_revision")
    try:
        result = observations.save(body["rule"], expected_revision=body["expected_revision"], source="management")
    except ValueError as exc:
        key = body["rule"].get("observation_id") if isinstance(body["rule"], dict) else None
        if isinstance(key, str) and key.strip() and observations.get(key) is None:
            raise HTTPException(status_code=404, detail="没有这项观察") from None
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result.get("conflict"):
        return JSONResponse({"detail": "观察已被修改，请重读最新版本后再编辑。", **result}, status_code=409)
    return result

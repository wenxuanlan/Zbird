"""管理端与工具共用个人技能的版本、合成试跑和冲突检查。"""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from .. import db, memory_manage, skills
from .manual import ManualRoute


router = APIRouter(prefix="/api/zb/skills", tags=["竹鸟个人技能"], route_class=ManualRoute)


def _experience_sources(ids: list[int]) -> list[dict]:
    """管理详情显示现状；技能快照只存编号，不冻结已过期的经验或复制其正文。"""
    if not ids:
        return []
    with db.ro() as conn:
        conn.execute("BEGIN")
        slots = ",".join("?" for _ in ids)
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM experiences WHERE id IN ({slots})", ids)]
        current = {r["id"]: r for r in memory_manage.reviewed("experiences", rows, conn=conn)}
    titles = {r["id"]: r["title"] for r in rows}
    return [dict(id=eid, title=titles.get(eid, ""),
                 state="missing" if eid not in titles else "retracted" if eid not in current
                 else "uncertain" if current[eid].get("_uncertain") else "current") for eid in ids]


@router.get("")
def list_skills(query: str = "", limit: int = 20, offset: int = 0):
    try:
        return skills.find_skill(query, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/{skill_id}")
def read_skill(skill_id: str, revision: int | None = None):
    from .. import skill_runs
    try:
        row = skills.read_skill(skill_id, revision)
        if row is None:
            raise HTTPException(status_code=404, detail="没有这项技能或版本")
        return {**row, "history": skills.history(skill_id), "runs": skill_runs.summaries(skill_id),
                "experience_sources": _experience_sources(row["experience_ids"])}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("")
def save_skill(body: dict[str, Any]):
    if body.keys() != {"record", "expected_revision"}:
        raise HTTPException(status_code=422, detail="请只提供 record 和 expected_revision")
    try:
        result = skills.save(body["record"], expected_revision=body["expected_revision"], source="management")
    except ValueError as exc:
        key = body["record"].get("skill_id") if isinstance(body["record"], dict) else None
        if isinstance(key, str) and key.strip() and skills.read_skill(key) is None:
            raise HTTPException(status_code=404, detail="没有这项技能") from None
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result.get("conflict"):
        return JSONResponse({"detail": "技能已被修改，请重读最新版本后再编辑。", **result}, status_code=409)
    return result


@router.post("/test")
def trial_skill(body: dict[str, Any]):
    if "record" not in body or body.keys() - {"record", "expected_revision"}:
        raise HTTPException(status_code=422, detail="请提供 record，可选 expected_revision")
    try:
        result = skills.trial(body["record"], expected_revision=body.get("expected_revision"))
        if result.get("conflict"):
            raise HTTPException(status_code=409, detail="技能已被修改，未试跑。请核对草稿后重新读取。")
        return result
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

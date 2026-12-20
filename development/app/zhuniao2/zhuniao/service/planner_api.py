"""Planner HTTP adapter; validation is shared with the read-only tools."""
from __future__ import annotations

from typing import Any
from fastapi import APIRouter, Body, HTTPException, Query
from .. import planner
from .manual import ManualRoute

router = APIRouter(prefix="/api/zb/planner", tags=["竹鸟日历课表"], route_class=ManualRoute)


def _call(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/events")
def events(start: str = Query(""), end: str = Query("")) -> dict[str, Any]:
    return {"ok": True, "items": _call(planner.list_events, start, end)}


@router.get("/classes")
def classes() -> dict[str, Any]:
    return {"ok": True, "items": planner.list_classes()}


@router.post("/events")
def create_event(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"ok": True, "id": _call(planner.create, "events", body)}


@router.post("/classes")
def create_class(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"ok": True, "id": _call(planner.create, "classes", body)}


def _change(fn, kind: str, item_id: int, *args) -> dict[str, Any]:
    if not _call(fn, kind, item_id, *args):
        raise HTTPException(status_code=404, detail="没有这条日历/课程记录")
    return {"ok": True, "id": item_id}


@router.put("/events/{item_id}")
def edit_event(item_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _change(planner.update, "events", item_id, body)


@router.put("/classes/{item_id}")
def edit_class(item_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _change(planner.update, "classes", item_id, body)


@router.delete("/events/{item_id}")
def delete_event(item_id: int) -> dict[str, Any]:
    return _change(planner.delete, "events", item_id)


@router.delete("/classes/{item_id}")
def delete_class(item_id: int) -> dict[str, Any]:
    return _change(planner.delete, "classes", item_id)

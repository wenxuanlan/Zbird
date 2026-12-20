"""Persistent autonomous intent; the existing Runtime remains the only executor."""
from __future__ import annotations

import json
from typing import Any

from . import db
from .config import get_config
from .textutil import now_ms

KEY = "autonomy_state:v1"


def _decode(raw: str) -> dict[str, Any]:
    if not raw:
        return dict(enabled=True, still=False, goal="", phase="ready", inflight=False,
                    reason="", updated_ms=0)
    try:
        state = json.loads(raw)
        if (not isinstance(state, dict) or type(state["still"]) is not bool
                or type(state["inflight"]) is not bool
                or state["phase"] not in ("ready", "active", "waiting", "unknown")
                or not isinstance(state["goal"], str)):
            raise ValueError("invalid autonomous state")
        return state
    except (ValueError, TypeError, KeyError):
        # Corruption is never permission to start again.
        return dict(enabled=True, still=True, goal="", phase="unknown", inflight=False,
                    reason="自主状态损坏，需人工核对", updated_ms=0)


def load() -> dict[str, Any]:
    return _decode(db.meta_get(KEY, ""))


def intention_enabled() -> bool:
    """结束当前活动目标（waiting）不取消已经约好的下次机会。"""
    if not get_config().get("intention_wake_enabled"):
        return False
    state = load()
    return not state["still"] and state["phase"] != "unknown"


def update(*, require_unknown_idle: bool = False, transition=None, **fields: Any) -> dict[str, Any]:
    allowed = {"still", "goal", "phase", "inflight", "reason", "waiting_window"}
    if set(fields) - allowed:
        raise ValueError("unknown autonomous fields")
    with db.tx() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
        state = _decode(row["value"] if row else "")
        if require_unknown_idle and (state["phase"] != "unknown" or state["inflight"]):
            raise ValueError("autonomy is not idle unknown")
        if transition is not None:
            changes = transition(dict(state))
            if set(changes) - allowed:
                raise ValueError("unknown autonomous fields")
            fields.update(changes)
        if not fields:
            return state
        state.update(fields, updated_ms=now_ms())
        if state.get("waiting_window") is not None and not isinstance(state["waiting_window"], str):
            raise ValueError("invalid waiting window")
        encoded = json.dumps(state, ensure_ascii=False)
        if _decode(encoded) != state:
            raise ValueError("invalid autonomous state")
        conn.execute("INSERT INTO meta(key,value,updated_ms) VALUES(?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
                     (KEY, encoded, state["updated_ms"]))
    return state


def recover() -> None:
    """An interrupted autonomous round may have executed an unrecorded effect."""
    if load()["inflight"]:
        update(inflight=False, phase="unknown", reason="上次自主动作结果未确认，需人工核对")

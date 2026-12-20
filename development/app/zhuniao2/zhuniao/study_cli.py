"""Retired legacy startup option. Daily learning is owned by the host scheduler."""


def create_runtime(options, *, config_snapshot, now_ms):
    raise SystemExit("--study-persistent 已停用；旧消化由每日整理接管")

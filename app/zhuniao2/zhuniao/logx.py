"""竹鸟自己的日志。

为什么要自己写一个：服务进程、署理线程、接线员都可能出问题，
日志必须能按天落在同一个目录里，界面上一眼能看到"她刚才干了什么"。
只写给人和界面看，不做结构化上报（不联网）。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

from .paths import get_paths
from .textutil import day_key

_READY: set[str] = set()
_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"


def get_logger(name: str, *, level: str = "") -> logging.Logger:
    """拿一个写进 logs/ 的 logger（同一天同名字只装一次 handler）。"""

    from .config import get_config

    log = logging.getLogger(f"zhuniao.{name}")
    want = (level or str(get_config().get("log_level", "INFO"))).upper()
    log.setLevel(getattr(logging, want, logging.INFO))

    if name in _READY:
        return log

    paths = get_paths()
    try:
        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.FileHandler(
            paths.logs_dir / f"zhuniao-{day_key()}.log", encoding="utf-8"
        )
    except OSError:  # 目录写不了也不能让日志把主流程拖死
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler.setLevel(logging.DEBUG)
    log.addHandler(handler)
    log.propagate = False
    _READY.add(name)
    return log


def tail(lines: int = 200, *, name: str = "") -> list[str]:
    """读最近的日志（界面「日志」页用）。"""

    return tail_snapshot(lines, name=name)[1]


def tail_snapshot(lines: int = 200, *, name: str = "") -> tuple[str, list[str]]:
    """Choose once so the displayed filename and content cannot select different logs."""
    path = _latest(name)
    if path is None:
        return "", []
    try:
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return str(path), []
    return str(path), text[-max(1, int(lines)):]


def files() -> list[dict[str, Any]]:
    paths = get_paths()
    if not paths.logs_dir.exists():
        return []
    out = []
    for p in sorted(paths.logs_dir.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
        st = p.stat()
        out.append({"名字": p.name, "大小": st.st_size, "改动时间": int(st.st_mtime * 1000)})
    return out


def _latest(name: str = "") -> Path | None:
    paths = get_paths()
    if not paths.logs_dir.exists():
        return None
    cands = sorted(paths.logs_dir.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)
    if name:
        cands = [p for p in cands if name in p.name]
    else:
        # 「她的流水」只认 zhuniao-*.log。以前这里取「最后被改的那个 .log」，
        # 谁在刷就显示谁——模型通道（proxy.out.log）一忙，日志页就满屏
        # 「POST /v1/chat/completions」，看着像一直在弹东西。
        cands = [p for p in cands if p.name.startswith("zhuniao-")]
    return cands[0] if cands else None

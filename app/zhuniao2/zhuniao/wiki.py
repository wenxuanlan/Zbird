"""署理调研投递口：只剩看数，不再自动收货。

调研和写条目已经归原生子代理（spawn_subagent + save_knowledge）：她自己下单、
自己收结果、自己记进知识库。这个模块不再下单、也不再自动 import_drops——
历史投递文件留在原处不删不导入，只给界面报一下还剩几份、在哪个目录。

    竹鸟 ──▶ spawn_subagent / save_knowledge（原生活儿）
    历史文件 ──▶ data/dsh/kb-drop、工作区「知识条目」（只统计，不动）
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import dsh
from .paths import get_paths


def drop_dir() -> Path:
    p = get_paths().data_dir / "dsh" / "kb-drop"
    p.mkdir(parents=True, exist_ok=True)
    return p


def workspace_drop() -> Path:
    """署理的写作区里也留一个投递口（历史目录，只统计）。"""

    try:
        p = dsh.workspace() / "知识条目"
        p.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:  # noqa: BLE001 - 建不出来就退回老目录
        return drop_dir()


def drop_dirs() -> list[Path]:
    seen: list[Path] = []
    for p in (drop_dir(), workspace_drop()):
        if p not in seen:
            seen.append(p)
    return seen


def pending() -> int:
    n = 0
    for folder in drop_dirs():
        try:
            n += len(
                [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in (".json", ".md")]
            )
        except Exception:  # noqa: BLE001 - 某个投递口读不了不影响另一个
            continue
    return n


def stats() -> dict[str, Any]:
    return {
        "等收货": pending(),
        "投递目录": str(workspace_drop()),
        "备用投递目录": str(drop_dir()),
    }

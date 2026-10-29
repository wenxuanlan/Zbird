# -*- coding: utf-8 -*-
"""认图班：她自己一张张看过自己的表情包，写下「这是什么」「什么情绪」。

为什么要这一班：
1.0 搬过来的 100 张表情包，标签是当年脚本瞎猜的（有一批是「其他」），
她挑图时只能靠猜。她本来就有能看图的模型（deepseek-v4.1-flash 是带视觉的，
实测能认出「粉色头发、红色眼睛、Q版」），所以让她自己看一遍，
把「描述 / 情绪 / 她给几分」写进账本 —— 以后挑图就是她自己的品味，不是脚本的。

一次看几张由调用方决定（默认 8 张），看过的记 looked_ms，不会重复看。
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from typing import Any

from . import faces, llm
from .config import get_config
from .db import bump_stat, rows, run
from .logx import get_logger
from .paths import get_paths
from .textutil import now_ms, truncate

log = get_logger("worker.faces")

MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

EMOTIONS = tuple(faces.EMOTION_HINTS)

SYSTEM = (
    "你看表情包很准，一句话说清就行。"
    '只回 JSON：{"描述":"这张图是什么，20字内","情绪":"'
    + "/".join(EMOTIONS)
    + ' 里选一个","分":0到10的整数}。'
    "「分」是你觉得这张好不好用（够不够传神、能不能表达语气），别客气也别乱给高分。"
)


def _candidates(limit: int = 8) -> list[dict[str, Any]]:
    """挑没看过的：先看从没看过的，再看看过但还没分出情绪的。"""

    return rows(
        "SELECT * FROM faces WHERE looked_ms=0 ORDER BY ts_ms ASC LIMIT ?",
        (max(1, int(limit)),),
    )


def _image_part(path: Path, *, max_bytes: int = 4_000_000) -> dict[str, Any] | None:
    mime = MIME.get(path.suffix.lower())
    if not mime:
        return None
    try:
        with path.open('rb') as handle:
            data = handle.read(max_bytes + 1)  # 有限读：不按文件大小整块吃进内存
    except OSError:
        return None
    if len(data) > max_bytes:  # 太大就别硬塞给模型
        return None
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"},
    }


def look_at(limit: int = 8, *, only_id: int = 0) -> dict[str, Any]:
    """看几张表情包，把她的看法写回账本。"""

    cfg = get_config()
    if only_id:
        todo = rows("SELECT * FROM faces WHERE id=?", (int(only_id),))
    else:
        todo = _candidates(limit)
    seen = 0
    written = 0
    skipped: list[str] = []
    for row in todo:
        path = faces.file_path(str(row["local_file"]))
        part = _image_part(path)
        if part is None:
            skipped.append(f"#{row['id']} 看不了（{path.name}）")
            run("UPDATE faces SET looked_ms=? WHERE id=?", (now_ms(), int(row["id"])))
            continue
        try:
            out = llm.chat(
                [
                    {"role": "system", "content": SYSTEM},
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "这张表情包是什么？什么情绪？给几分？"}, part],
                    },
                ],
                max_tokens=max(int(cfg.llm_max_tokens or 1200), 1600),
                temperature=0.2,
                fallback_reasoning=False,  # 要 JSON 的场合不能让思考当正文：思考里常把我自己的要求原样复述回去
            )
            got = llm.parse_json(out) if out else None
        except Exception as exc:  # 一张看不成不算事，别把整班拖垮（实测被这个坑掉过一整轮）
            log.warning("认图失败 #%s：%s", row["id"], exc)
            # 标成看过了：不然它永远是头一张，每轮都卡在同一张上反复烧模型
            run("UPDATE faces SET looked_ms=? WHERE id=?", (now_ms(), int(row["id"])))
            skipped.append(f"#{row['id']} 没看成：{truncate(str(exc), 60, '')}")
            continue
        seen += 1
        if not isinstance(got, dict):
            run("UPDATE faces SET looked_ms=? WHERE id=?", (now_ms(), int(row["id"])))
            skipped.append(f"#{row['id']} 回话没听懂")
            continue
        desc = truncate(str(got.get("描述") or ""), 60, "")
        emo = str(got.get("情绪") or "").strip()
        try:
            score = float(got.get("分") or 0)
        except (TypeError, ValueError):
            score = 0.0
        old = [t for t in str(row.get("tags") or "").replace("[", "").replace("]", "").split(",") if t.strip()]
        tags = ",".join(dict.fromkeys(([emo] if emo in EMOTIONS else []) + old))
        run(
            "UPDATE faces SET summary=?, tags=?, score=?, looked_ms=?, reason=? WHERE id=?",
            (
                desc or str(row.get("summary") or ""),
                tags or str(row.get("tags") or ""),
                max(0.0, min(10.0, score)),
                now_ms(),
                truncate(f"她看过：{desc}（{emo}）", 200, ""),
                int(row["id"]),
            ),
        )
        written += 1
        bump_stat("learnings", 1)
    left = int(rows("SELECT COUNT(*) AS n FROM faces WHERE looked_ms=0")[0]["n"])
    return {
        "看了": seen,
        "记下了": written,
        "没看成": skipped,
        "还剩没看": left,
        "素材目录": str(get_paths().faces_dir),
    }


def report() -> dict[str, Any]:
    total = int(rows("SELECT COUNT(*) AS n FROM faces")[0]["n"])
    looked = int(rows("SELECT COUNT(*) AS n FROM faces WHERE looked_ms>0")[0]["n"])
    return {
        "表情包总数": total,
        "她看过的": looked,
        "还没看": total - looked,
        "她的评分最高": rows(
            "SELECT id, substr(summary,1,22) AS 描述, score FROM faces WHERE looked_ms>0 ORDER BY score DESC LIMIT 5"
        ),
    }


if __name__ == "__main__":
    import json

    from .db import init_schema

    init_schema()
    print(json.dumps(look_at(int(sys.argv[1]) if len(sys.argv) > 1 else 4), ensure_ascii=False, indent=2))

"""上网工具：搜、读、追番。

搜索本体在 zhuniao/web_search.py（bing / ddg / tavily 三个免费引擎，失败与 0 结果依次回退，
带 5 分钟搜索缓存）；这里只负责登记工具、把结果拼成给模型看的文本，以及网页正文缓存——
「读到的东西」要落盘，不然下次又得重新抓，还容易被限流。

只用标准库（urllib）——她的工具箱不引额外依赖，部署少一个坑。
"""

from __future__ import annotations

import gzip
import html
import json
import re
import time
import urllib.error
import urllib.request
import zlib
from typing import Any

from .. import file_url
from ..config import get_config
from ..db import rows, run
from ..paths import get_paths
from ..textutil import jdumps, now_ms, truncate
from ..web_search import search as _web_search
from . import Param, register
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TIMEOUT = 15


# --------------------------------------------------------------------------
# 底层 HTTP
# --------------------------------------------------------------------------


def _decode(raw: bytes, encoding: str) -> str:
    if encoding == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif encoding == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch(url: str, *, timeout: int = TIMEOUT, headers: dict[str, str] | None = None) -> str:
    """抓一个网页（GET）。失败抛 RuntimeError，由工具层翻译成人话。"""

    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return _decode(raw, str(resp.headers.get("Content-Encoding", "")).lower())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"连不上：{exc}") from exc


def fetch_json(url: str, *, timeout: int = TIMEOUT) -> Any:
    return json.loads(fetch(url, timeout=timeout, headers={"Accept": "application/json"}))


def _strip_tags(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\u3000]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --------------------------------------------------------------------------
# 搜索（本体在 zhuniao/web_search.py；这里只负责登记工具与输出适配）
# --------------------------------------------------------------------------


@register(
    "web_search",
    "上网搜一下（bing / ddg / tavily 三个免费引擎，失败或没结果自动换下一个）。问时事、查资料、找番剧信息都用它。",
    [Param("q", "string", "搜什么（关键词或问句都行，原样交给引擎）", required=True),
     Param("count", "int", "要几条，1~8", default=5),
     Param("engine", "string", "可选 bing / ddg / tavily；留空用配置的引擎，历史 baidu 按 bing", default=""),
     Param("time_range", "string", "可选 day / week / month / year；留空不过滤", default="")],
    scope="上网",
)
def web_search(q: str, count: int = 5, engine: str = "", time_range: str = "") -> dict[str, Any]:
    """保留 1.0 的调用契约（q, count），其余交给 web_search.search；返回 {ok, text, payload}。"""

    return _web_search(str(q), engine=str(engine or ""), count=count, time_range=str(time_range or ""))


@register(
    "web_read",
    "读一个网页的正文（给网址）。搜索结果只有摘要，要细节就点进去读。",
    [Param("url", "string", "网址", required=True),
     Param("max_chars", "int", "最多读多少字", default=3000)],
    scope="上网",
)
def web_read(url: str, max_chars: int = 3000) -> dict[str, Any]:
    target = str(url).strip()
    if not target.startswith("http"):
        return {"ok": False, "text": "这个不是网址。"}
    try:
        page = fetch(target, timeout=20)
    except RuntimeError as exc:
        return {"ok": False, "text": f"打不开这个页面：{exc}"}
    title = ""
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    if m:
        title = _strip_tags(m.group(1))
    text = _strip_tags(page)
    limit = max(400, min(20000, int(max_chars or 3000)))
    body = text[:limit]
    try:
        cache = get_paths().workspace_dir / "web"
        if any(file_url._linked(p) for p in (cache, *cache.parents)):
            raise OSError("web cache 沿路径是链接")
        cache.mkdir(parents=True, exist_ok=True)
        dst = cache / f"{abs(hash(target)) & 0xFFFFFFFF:08x}.txt"
        if file_url._linked(dst):
            raise OSError("web cache 目标是链接")
        dst.write_text(f"{title}\n\n{text}", encoding="utf-8")
    except OSError:
        pass
    return f"{title}\n{target}\n{'-' * 20}\n{body}"


# --------------------------------------------------------------------------
# 追番
# --------------------------------------------------------------------------

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _bgm_calendar() -> list[dict[str, Any]]:
    """拿 Bangumi 的每日放送表（带一天缓存）。"""

    today = time.strftime("%Y-%m-%d")
    cached = rows("SELECT * FROM anime WHERE date=?", (today,))
    if cached and cached[0].get("items"):
        try:
            return json.loads(str(cached[0]["items"]))
        except ValueError:
            pass
    base = str(get_config().get("anime_source", "https://api.bgm.tv") or "https://api.bgm.tv").rstrip("/")
    data = fetch_json(f"{base}/calendar", timeout=20)
    items = data if isinstance(data, list) else []
    if items:
        run(
            "INSERT INTO anime(date, weekday, items, fetched_ms) VALUES(?,?,?,?) "
            "ON CONFLICT(date) DO UPDATE SET items=excluded.items, fetched_ms=excluded.fetched_ms",
            (today, time.strftime("%w"), jdumps(items), now_ms()),
        )
    return items


@register(
    "anime_schedule",
    "查番剧播出表：今天/本周几/这一季有什么在播。",
    [Param("when", "string", "today｜周一~周日｜season", default="today"),
     Param("limit", "int", "要几条，今天最多 12，其余最多 40", default=20)],
    scope="上网",
)
def anime_schedule(when: str = "today", limit: int = 20) -> dict[str, Any]:
    want = str(when or "today").strip()
    n = max(1, min(40, int(limit or 20)))
    try:
        cal = _bgm_calendar()
    except (RuntimeError, ValueError) as exc:
        return {"ok": False, "text": f"番剧表拿不到（{exc}）。等会儿再问，或者问主人。"}
    if not cal:
        return "番剧表是空的。"

    def names(day: dict[str, Any], cap: int) -> list[str]:
        out = []
        for s in (day.get("items") or [])[:cap]:
            name = str(s.get("name_cn") or s.get("name") or "").strip()
            if not name:
                continue
            out.append(name)
        return out

    def day_of(idx: int) -> dict[str, Any] | None:
        for d in cal:
            if int(d.get("weekday", {}).get("id", 0) or 0) == idx:
                return d
        return None

    today_idx = int(time.strftime("%w")) or 7  # Bangumi: 1=周一，7=周日
    out: list[str] = []
    if want in ("today", "今天", ""):
        day = day_of(today_idx)
        if day:
            out = names(day, min(n, 12))
        head = f"今天（{WEEKDAYS[(today_idx - 1) % 7]}）在播："
    elif want in WEEKDAYS:
        idx = WEEKDAYS.index(want) + 1
        day = day_of(idx)
        if day:
            out = names(day, n)
        head = f"{want}在播："
    else:  # season：整周
        head = "这一季在播："
        for i, d in enumerate(cal):
            ns = names(d, max(2, n // max(1, len(cal))))
            if ns:
                wd = WEEKDAYS[(int(d.get("weekday", {}).get("id", 1) or 1) - 1) % 7]
                out.append(f"【{wd}】" + "、".join(ns))
    if not out:
        return f"{head}（没查到）"
    return head + "\n" + ("\n".join(out) if want not in ("today", "今天", "") or len(out) > 1 else "、".join(out))


@register(
    "web_cache_list",
    "看看自己最近读过哪些网页（省得重复抓）。",
    [Param("limit", "int", "看几条", default=10)],
    scope="上网",
)
def web_cache_list(limit: int = 10) -> dict[str, Any]:
    paths = get_paths()
    files: list = []
    seen: set[str] = set()
    # 旧 cache/web 只读兼容：列出来，不搬迁，不覆盖新根同名记录。
    for cache in (paths.workspace_dir / "web", paths.cache_dir / "web"):
        if not cache.exists():
            continue
        for f in cache.glob("*.txt"):
            if f.name in seen or any(file_url._linked(p) for p in (f, *f.parents)):
                continue
            seen.add(f.name)
            files.append(f)
    files = sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[: int(limit)]
    if not files:
        return "还没读过网页。"
    out = []
    for f in files:
        try:
            head = f.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
        except OSError:
            continue
        out.append(f"- {truncate(head[0] if head else f.name, 60)}（{time.strftime('%m-%d %H:%M', time.localtime(f.stat().st_mtime))}）")
    return "\n".join(out)

"""竹鸟2.0 通用小工具：时间、文本、哈希、相似度。

1.0 的时间格式是「2026-10-16 13:51」「2026-10-16 12:00:00」和毫秒时间戳混用，
迁移和兼容层都要能双向转换，所以统一放这里。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

CN_TZ = timezone(timedelta(hours=8))

# 与 1.0 一致的两种文本时间格式（短格式不带秒）
_FMT_SHORT = "%Y-%m-%d %H:%M"
_FMT_FULL = "%Y-%m-%d %H:%M:%S"
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")


def now_ms() -> int:
    return int(time.time() * 1000)


def now_s() -> float:
    return time.time()


def ts_text(ms: int, with_seconds: bool = False) -> str:
    """毫秒 -> 「2026-10-16 13:51」/「2026-10-16 12:00:00」。"""

    dt = datetime.fromtimestamp(ms / 1000, tz=CN_TZ)
    return dt.strftime(_FMT_FULL if with_seconds else _FMT_SHORT)


def parse_ts(value: Any) -> int:
    """把 1.0 里各种时间写法统一成毫秒时间戳。

    支持：毫秒 int、秒 int、"2026-10-16 13:51"、"...12:00:00"、ISO8601（含 Z）
    """

    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        v = int(value)
        # 1.0 的 _ms 是毫秒；秒级时间戳（10 位）自动升位
        return v * 1000 if v < 10_000_000_000 else v
    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit():
        return parse_ts(int(text))
    for fmt in (_FMT_FULL, _FMT_SHORT):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    if _ISO_RE.match(text):
        t = text.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(t)
        except ValueError:
            return 0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        return int(dt.timestamp() * 1000)
    return 0


def day_key(ms: int | None = None) -> str:
    return ts_text(ms if ms else now_ms()).split(" ")[0]


def weekday_cn(ms: int | None = None) -> str:
    names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    dt = datetime.fromtimestamp((ms or now_ms()) / 1000, tz=CN_TZ)
    return names[dt.weekday()]


# ---------------- 文本 ----------------


_WS_RE = re.compile(r"[ \t\u3000]+")
_PUNCT_RE = re.compile(r"[\s\.,;:!?，。；：！？、~～…—\-_（）()\[\]【】\"'“”‘’]+")


def norm_text(text: str) -> str:
    """归一化：去多余空白、统一小写。用于去重与关键词匹配。"""

    if not text:
        return ""
    return _WS_RE.sub(" ", str(text)).strip().lower()


def dedup_key(*parts: Any, prefix: str = "") -> str:
    """稳定去重键（sha1 前 16 位），相同内容必然相同。"""

    raw = "\u0001".join(norm_text(str(p)) if p is not None else "" for p in parts)
    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}{h}" if prefix else h


def sim_key(text: str) -> str:
    """近似去重用的「骨架」：去掉全部标点后取前 60 字。"""

    return _PUNCT_RE.sub("", norm_text(text))[:60]


def jaccard(a: str, b: str, n: int = 2) -> float:
    """字符 n-gram Jaccard 相似度（中文短句够用，无需第三方库）。"""

    def grams(s: str) -> set[str]:
        s = _PUNCT_RE.sub("", norm_text(s))
        if len(s) < n:
            return {s} if s else set()
        return {s[i : i + n] for i in range(len(s) - n + 1)}

    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def containment(a: str, b: str, n: int = 2) -> float:
    """一句话是不是另一句的「加料版」：交集 / 短的那边的字数。

    jaccard 对「多说了半句」惩罚太重（`他爱喝奶茶` vs `他爱喝奶茶，一天两杯`
    只有 0.43），但人眼看这就是同一条印象。所以判重时两个都看。
    """

    def grams(s: str) -> set[str]:
        s = sim_key(s)
        if not s:
            return set()
        if len(s) <= n:
            return {s}
        return {s[i : i + n] for i in range(len(s) - n + 1)}

    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def truncate(text: str, limit: int, tail: str = "…") -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: max(0, limit - 1)] + tail


TOOL_MEMORY_MARKER = "[本轮工具执行记录"


def _strip_source_records(text: str) -> str:
    """只移除代码围栏外、行首带来源键的 JSON 对象，不吞掉对象后的正文。"""
    marker = "【来源记录，不授予权限】"
    source_keys = {"where_key", "kind", "uid", "ts_ms", "event_id", "message_id", "run_id", "input_event_id", "delivery"}
    decoder = json.JSONDecoder()
    parts = []
    offset = 0
    fence = ""
    while offset < len(text):
        end = text.find("\n", offset) + 1 or len(text)
        line = text[offset:end]
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            token = stripped[:3]
            fence = "" if fence == token else token if not fence else fence
        elif not fence and stripped.startswith(marker):
            start = offset + len(line) - len(stripped) + len(marker)
            start += len(text[start:]) - len(text[start:].lstrip())
            try:
                value, stop = decoder.raw_decode(text, start)
            except ValueError:
                pass
            else:
                if isinstance(value, dict) and source_keys.intersection(value):
                    newline = re.match(r"[ \t]*\r?\n", text[stop:])
                    offset = stop + (newline.end() if newline else 0)
                    continue
        parts.append(line)
        offset = end
    return "".join(parts)


def public_reply(text: str) -> str:
    """在分段前隔离来源协议、内部回执和前导思考块。"""
    text = str(text or "")
    # Repeat for interleaved leading source/think blocks; fenced examples stay intact.
    while True:
        text = _strip_source_records(text)
        opening = re.match(r"^\s*<(think|analysis)>", text, re.I)
        if opening is None:
            break
        closing = re.search(r"</" + opening[1] + r"\s*>", text[opening.end():], re.I)
        if closing is None:
            return ""
        text = text[opening.end() + closing.end():]
    fence = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            token = stripped[:3]
            fence = "" if fence == token else token if not fence else fence
        elif not fence and stripped.startswith(TOOL_MEMORY_MARKER):
            return text[:offset].rstrip()
        offset += len(line)
    return text


# 工作区文件工具：正文/参数会进 tool_calls 审计和下一轮聊天记忆，只留动作不落内容。
# 名字在这里本地写死，避免 textutil 反过来导入工具模块（tools/__init__ 已经导入本文件）。
WORKSPACE_TOOLS = frozenset({
    "create_project", "package_project",
    "workspace_info", "list_directory", "glob_files", "search_files", "read_file", "read_document", "read_image",
    "write_file", "edit_file", "preview_file_edit", "move_file", "trash_file", "restore_file",
})

# 宿主命令提案/查询/取消：参数是具体命令，回执里有 token 和路径，同样只留动作不落内容。
# 与 tools.host_commands.HOST_COMMAND_TOOLS 同名同义，这里本地写死避免反向导入。
HOST_COMMAND_TOOLS = frozenset({"run_command", "command_status", "cancel_command"})

# 下载 URL/输出可能含签名、cookie、私有标题；审计只留动作。
VIDEO_DOWNLOAD_TOOLS = frozenset({"download_video", "video_download_status", "cancel_video_download"})

# 工作上下文：摘要和归档原文是会话原文，参数与回执都不得进 tool_calls / 镜像 / 日志。
WORK_CONTEXT_TOOLS = frozenset({"compress_context", "read_context_archive", "search_context_details"})

# 子代理续聊/停止：message/read/stop 带的是子会话原文与结论，同样只留动作不落内容。
SUBAGENT_CONVERSATION_TOOLS = frozenset({"message_subagent", "read_subagent", "stop_subagent"})


def tool_record(name: str, record: dict[str, Any]) -> dict[str, Any]:
    """Sanitize record copies only; never execution inputs or results."""
    from . import activity_context

    out = dict(record)
    if name in {"video_transcript", "video_status", "video_context"}:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = None
        for key in ("text", "result", "error"):
            if out.get(key):
                out[key] = "视频查阅仅记录操作状态。"
        return out
    if name in {"recent_chat", "qq_history"}:
        # Keep the lookup scope and outcome, not another copy of the conversation.
        for key in ("raw", "payload"):
            if key in out:
                out[key] = None
        for key in ("text", "result"):
            if out.get(key):
                out[key] = "聊天查阅仅记录操作状态。"
        return out
    if name in activity_context.TOOLS:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True, "reason": "activity_state"}
        for key in ("text", "result"):
            if key in out:
                out[key] = activity_context.fact(name, out[key])
        return out
    if name in {"revise_person", "who_is", "recall_memory", "read_impressions", "inspect_memory", "learn_experience",
                "edit_memory", "note_person", "intentions", "observations", "read_method", "skills", "spaces", "task_progress"}:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True, "reason": "memory_content"}
        for key in ("text", "result", "error"):
            if out.get(key):
                out[key] = "记忆工具记录仅保留操作状态。"
        return out
    if name in {"desktop_windows", "desktop_view", "desktop_action"}:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True, "reason": "desktop_observation"}
        for key in ("text", "result", "error"):
            if out.get(key):
                out[key] = "[desktop record redacted]"
    elif name in {"browser_tabs", "browser_open", "browser_read", "browser_action", "browser_download",
                "kazumi_sources", "kazumi_search", "kazumi_episodes", "kazumi_resolve"}:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True, "reason": "browser_content_privacy"}
        for key in ("text", "result", "error"):
            if key in out:
                out[key] = "[browser record redacted]"
    elif name in {"send_file", "read_qq_attachment", "download_qq_attachment"}:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True, "reason": "qq_attachment_privacy" if name in {"read_qq_attachment", "download_qq_attachment"} else "file_source_privacy"}
        for key in ("text", "result", "error"):
            if key in out:
                out[key] = f"[{name} record redacted]"
    elif name in VIDEO_DOWNLOAD_TOOLS:
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True, "reason": "video_download_privacy"}
        for key in ("text", "result", "error"):
            if key in out:
                out[key] = "[video_download record redacted]"
    elif name in WORKSPACE_TOOLS or name in HOST_COMMAND_TOOLS:
        workspace = name in WORKSPACE_TOOLS
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True,
                            "reason": "workspace_file_privacy" if workspace else "host_command_privacy"}
        for key in ("text", "result", "error"):
            if key in out:
                out[key] = "[workspace record redacted]" if workspace else "[host_command record redacted]"
    elif name in WORK_CONTEXT_TOOLS or name in SUBAGENT_CONVERSATION_TOOLS:
        context = name in WORK_CONTEXT_TOOLS
        for key in ("args", "raw", "payload"):
            if key in out:
                out[key] = {"redacted": True,
                            "reason": "work_context_privacy" if context else "subagent_conversation_privacy"}
        for key in ("text", "result", "error"):
            if key in out:
                out[key] = "[work_context record redacted]" if context else "[subagent_conversation record redacted]"
    return out


def strip_mention(text: str, bot_name: str = "") -> str:
    """去掉 @昵称 前缀与 CQ 码。"""

    out = re.sub(r"\[CQ:[^\]]+\]", "", str(text or ""))
    out = re.sub(r"@\S{1,24}\s*", "", out)
    out = re.sub(r"^[\s:：,，]+", "", out)
    return out.strip()


def has_mention(text: str, bot_id: str = "", name: str = "") -> bool:
    t = str(text or "")
    if "[CQ:at" in t and (bot_id and f"qq={bot_id}" in t):
        return True
    if name and f"@{name}" in t:
        return True
    return False


def extract_keywords(text: str, limit: int = 8) -> list[str]:
    """粗粒度关键词：中文 2-4 字切分 + 英文数字词。"""

    text = norm_text(text)
    words: list[str] = re.findall(r"[a-z][a-z0-9_]{1,20}", text)
    han = re.sub(r"[^\u4e00-\u9fff]", " ", text)
    for chunk in han.split():
        for size in (2, 3, 4):
            for i in range(0, max(0, len(chunk) - size + 1)):
                words.append(chunk[i : i + size])
    stop = {
        "这个",
        "那个",
        "什么",
        "怎么",
        "我们",
        "你们",
        "他们",
        "就是",
        "可以",
        "不是",
        "没有",
        "一个",
        "现在",
        "还是",
        "因为",
        "所以",
        "如果",
        "然后",
        "真的",
        "觉得",
        "知道",
    }
    seen: list[str] = []
    for w in words:
        if len(w) < 2 or w in stop:
            continue
        if w not in seen:
            seen.append(w)
        if len(seen) >= limit:
            break
    return seen


# ---------------- 哈希 / 指纹 ----------------


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------- 随机 ----------------


def chance(p: float) -> bool:
    return random.random() < max(0.0, min(1.0, p))


def jitter(base: int, ratio: float = 0.25) -> int:
    """在 base 上下 ratio 比例内抖动，用于拟人化延迟。"""

    delta = int(base * ratio)
    return max(0, base + random.randint(-delta, delta))


def pick_weighted(items: Sequence[Any], weights: Sequence[float]) -> Any:
    if not items:
        return None
    total = float(sum(weights)) or 1.0
    r = random.random() * total
    acc = 0.0
    for it, w in zip(items, weights):
        acc += float(w)
        if r <= acc:
            return it
    return items[-1]


# ---------------- JSON ----------------


def jloads(text: Any, default: Any = None) -> Any:
    if text is None or text == "":
        return default
    if isinstance(text, (list, dict)):
        return text
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def jdumps(obj: Any) -> str:
    return json.dumps(obj if obj is not None else {}, ensure_ascii=False)


def as_list(value: Any) -> list[Any]:
    """把 JSON 字符串 / 列表 / 单值统一成 list。"""

    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        parsed = jloads(value, None)
        if isinstance(parsed, list):
            return parsed
        return [value] if value.strip() else []
    return [value]


def batched(items: Iterable[Any], size: int) -> Iterable[list[Any]]:
    buf: list[Any] = []
    for it in items:
        buf.append(it)
        if len(buf) >= size:
            yield buf
            buf = []
    if buf:
        yield buf

"""模型方案的高级请求选项：include_body / exclude_body / include_headers。

合同（docs/竹鸟原生执行与模型直连收敛施工方案.md 第 3 节）：

- 顺序：标准构造 → 协议适配 → 现有 reasoning → include_body 顶层覆盖 →
  exclude_body 顶层删除 → header 大小写不敏感覆盖 → 最终协议/类型有效性检查 → 预算/HTTP。
- 不递归合并、不静默修正：给了就整块替换，给坏了直接拒绝（固定文案，不回显输入）。
- include_body 与 exclude_body 指向同一个键是允许的：删除在覆盖之后执行，排除最后生效
  （可以留一份 include_body 模板，临时把某个字段排除掉）。
- 不得把 stream 覆盖成真；messages/tools 等结构变更要在发请求前过最终形状检查。
- Header 禁 CR/LF、无效名、Host/Content-Length 与逐跳头；Authorization 允许显式覆盖，
  但自定义 header 值一律当敏感处理：公开视图只给名称，错误/日志不带值。
- include_body 可能带私有模板参数，同样不进日志/异常正文。
- 未提交 ≠ 清空：提交对象里没写的子键继承旧值；显式 include_headers: {} 才是清空。
- 换接口地址时旧 header 非空、而本次又没显式给 include_headers → 拒绝（固定文案，原配置不变）：
  既不静默把旧 header 带到新上游，也不静默把它们丢掉。
- 空配置必须与不配置逐字节等价（llm.chat 只在非空时才调用 apply）。
"""
from __future__ import annotations

import copy
import json
import math
import re
from typing import Any
from urllib.parse import urlsplit

# 活动配置里的载体：zhuniao.toml 的普通字符串键（不进 DEFAULTS，因此不会出现在
# 设置页遍历 DEFAULTS 的公开视图里；读回仍是字符串，TOML 往返不丢结构）。
CONFIG_KEY = "llm_request_options"

SUB_KEYS = ("include_body", "exclude_body", "include_headers")
MAX_TEXT = 32_000  # 一份 JSON 文本的上限，只防异常大值
MAX_KEY = 128
MAX_HEADER_VALUE = 8_192
MAX_DEPTH = 6

# header 名必须是 RFC 7230 token。
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# 由传输层决定、或被代理改写的头：自定义值只会把请求搞坏或绕过代理。
_FORBIDDEN_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection", "keep-alive",
    "proxy-connection", "proxy-authenticate", "te", "trailer", "upgrade", "expect",
})


def empty() -> dict[str, Any]:
    """空结构：与"没配过"完全同义。"""

    return {"include_body": {}, "exclude_body": [], "include_headers": {}}


def _control(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def _plain(value: Any, depth: int = 0) -> Any:
    """只放行 JSON 值并深拷贝；NaN/Inf、非字符串键、失控嵌套一律拒绝。"""

    if depth > MAX_DEPTH:
        raise ValueError("include_body 嵌套过深")
    if value is None or isinstance(value, bool) or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("include_body 不能包含 NaN 或无穷大")
        return value
    if isinstance(value, list):
        return [_plain(item, depth + 1) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > MAX_KEY or _control(key):
                raise ValueError("include_body 的键名无效")
            out[key] = _plain(item, depth + 1)
        return out
    raise ValueError("include_body 只能包含 JSON 值")


def normalize(value: Any) -> dict[str, Any]:
    """严格校验一份提交值；只保留出现过的子键（没写＝沿用旧值，不代表清空）。"""

    if not isinstance(value, dict):
        raise ValueError("高级请求设置必须是对象")
    if set(value) - set(SUB_KEYS):
        raise ValueError("高级请求设置只允许 include_body、exclude_body、include_headers 三项")

    out: dict[str, Any] = {}
    if "include_body" in value:
        body = value["include_body"]
        if not isinstance(body, dict):
            raise ValueError("include_body 必须是对象")
        cleaned: dict[str, Any] = {}
        for key, item in body.items():
            if not isinstance(key, str) or not key or len(key) > MAX_KEY or _control(key):
                raise ValueError("include_body 的键名无效")
            if key == "stream" and item is not False:
                # 核心只发非流式请求：高级参数不能把它掀成流式。
                raise ValueError("include_body 不能把 stream 覆盖成真")
            cleaned[key] = _plain(item)
        out["include_body"] = cleaned

    if "exclude_body" in value:
        excluded = value["exclude_body"]
        if not isinstance(excluded, list):
            raise ValueError("exclude_body 必须是数组")
        names: list[str] = []
        for item in excluded:
            if not isinstance(item, str) or not item or len(item) > MAX_KEY or _control(item):
                raise ValueError("exclude_body 的每一项必须是非空键名")
            if item in names:
                raise ValueError("exclude_body 不能重复同一个键名")
            names.append(item)
        out["exclude_body"] = names

    if "include_headers" in value:
        headers = value["include_headers"]
        if not isinstance(headers, dict):
            raise ValueError("include_headers 必须是对象")
        cleaned_h: dict[str, str] = {}
        seen: set[str] = set()
        for name, item in headers.items():
            if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name) or len(name) > MAX_KEY:
                raise ValueError("include_headers 的 header 名无效")
            low = name.lower()
            if low in _FORBIDDEN_HEADERS or low.startswith("proxy-"):
                raise ValueError("include_headers 不能设置 Host、Content-Length 或逐跳 header")
            if low in seen:
                raise ValueError("include_headers 不能出现仅大小写不同的重复 header")
            if not isinstance(item, str) or len(item) > MAX_HEADER_VALUE or _control(item):
                raise ValueError("include_headers 的 header 值必须是不含控制字符的文本")
            seen.add(low)
            cleaned_h[name] = item
        out["include_headers"] = cleaned_h

    # 同一个键既写又删是允许的：执行顺序固定为"先覆盖、后删除"，所以排除最后生效
    # （可以保留一份 include_body 模板，临时把某个字段排除掉）。
    return out


def full(value: Any) -> dict[str, Any]:
    """补齐三项的完整结构（缺失＝空）。"""

    given = normalize(value) if value is not None else {}
    return {"include_body": given.get("include_body", {}),
            "exclude_body": given.get("exclude_body", []),
            "include_headers": given.get("include_headers", {})}


def resolve(submitted: Any, previous: Any = None) -> dict[str, Any]:
    """提交值覆盖旧值；没提交的子键继承旧值（include_headers 由调用方先确认地址未变）。"""

    return {**full(previous), **(normalize(submitted) if submitted is not None else {})}


def dump(value: Any) -> str:
    """完整结构 → 配置里的 JSON 文本（三项都写出来，读回时能看见显式 include_headers）。"""

    return json.dumps(full(value), ensure_ascii=False, separators=(",", ":"))


def parse_text(text: Any) -> dict[str, Any]:
    """配置文本 → 只含真正写了的子键；用来区分「显式提交」和「补出来的空对象」。"""

    if text is None or text == "":
        return {}
    if not isinstance(text, str):
        raise ValueError("高级请求设置必须是 JSON 文本")
    if len(text) > MAX_TEXT:
        raise ValueError("高级请求设置过长")
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise ValueError("高级请求设置不是合法 JSON") from None
    if not isinstance(data, dict):
        raise ValueError("高级请求设置必须是对象")
    return normalize(data)


def normalize_text(text: Any) -> dict[str, Any]:
    """配置里的 JSON 文本 → 完整结构；空串/None = 未配置。错误不含原文。"""

    return full(parse_text(text))


HEADER_CONFIRM_REQUIRED = "更改接口地址时必须显式重填或清空自定义 header（include_headers 传 {} 即清空）"


def header_change_blocked(old_base: Any, new_base: Any, previous: Any, given: set[str]) -> bool:
    """换地址 + 旧 header 非空 + 本次没显式给 include_headers → 必须拒绝。

    既不静默把旧 header 带到新上游，也不静默丢掉它们；地址一律按 rstrip("/") 比较，
    配置总入口和模型方案入口用同一把尺。
    """

    if str(old_base or "").rstrip("/") == str(new_base or "").rstrip("/"):
        return False
    if not full(previous)["include_headers"]:
        return False
    return "include_headers" not in given


def public(value: Any) -> dict[str, Any]:
    """公开视图：header 只列名称，值一概不出门（门也没有）。

    保存时也不接受回填占位串：include_headers 是名称→真值的对象，没有占位这一说；
    UI 想保留旧 header 就别提交 include_headers，想清空就提交 {}。
    """

    data = full(value)
    return {"include_body": data["include_body"],
            "exclude_body": list(data["exclude_body"]),
            "header_names": list(data["include_headers"]),
            "headers_saved": bool(data["include_headers"])}


def redact(text: Any) -> str:
    """把配置里的 JSON 文本换成公开视图文本（/api/config 脱敏用）；坏值返回空串。"""

    try:
        view = public(normalize_text(text))
    except ValueError:
        return ""
    if not (view["include_body"] or view["exclude_body"] or view["header_names"]):
        return ""
    return json.dumps(view, ensure_ascii=False, separators=(",", ":"))


def _message_ok(message: Any) -> bool:
    """只查已知字段的类型：role 文本、content 文本/parts 列表/空、tool_calls 列表。"""

    if not isinstance(message, dict):
        return False
    role = message.get("role")
    if not isinstance(role, str) or not role.strip():
        return False
    content = message.get("content")
    if content is not None and not isinstance(content, (str, list)):
        return False
    calls = message.get("tool_calls")
    if calls is not None and not isinstance(calls, list):
        return False
    return True


def _tool_ok(tool: Any) -> bool:
    """OpenAI 形状：{"type": "function", "function": {"name": ..., "parameters": {...}}}。"""

    if not isinstance(tool, dict):
        return False
    function = tool.get("function")
    if not isinstance(function, dict):
        return False
    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        return False
    parameters = function.get("parameters")
    return parameters is None or isinstance(parameters, dict)


def _gemini_content_ok(item: Any) -> bool:
    """generateContent 形状：{"role"?: str, "parts": [非空对象...]}。"""

    if not isinstance(item, dict):
        return False
    role = item.get("role")
    if role is not None and not isinstance(role, str):
        return False
    parts = item.get("parts")
    return isinstance(parts, list) and bool(parts) \
        and all(isinstance(part, dict) for part in parts)


def _final_check(payload: Any, url: str) -> None:
    """发请求前的最终形状检查：协议、类型、messages/contents 结构。"""

    if not isinstance(payload, dict) or not payload:
        raise ValueError("最终请求体必须是非空对象")
    if "stream" in payload and payload["stream"] is not False:
        raise ValueError("最终请求体的 stream 必须保持 false")
    path = urlsplit(url).path
    # 用最终 URL 判协议：头/体被改坏时要报"contents 不见了"，而不是含糊地报缺模型名。
    gemini = path.endswith(":generateContent")
    responses = path.rstrip("/").endswith("/responses")
    if responses:
        from .responses import validate
        validate(payload)
    elif gemini:
        contents = payload.get("contents")
        if not isinstance(contents, list) or not contents \
                or not all(_gemini_content_ok(item) for item in contents):
            raise ValueError("最终请求体的 contents 结构无效")
        generation = payload.get("generationConfig")
        if generation is not None and not isinstance(generation, dict):
            raise ValueError("最终请求体的 generationConfig 必须是对象")
    else:
        model = payload.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("最终请求体缺少模型名")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages \
                or not all(_message_ok(message) for message in messages):
            raise ValueError("最终请求体的 messages 结构无效")
        tools = payload.get("tools")
        if tools is not None and (not isinstance(tools, list)
                                  or not all(_tool_ok(tool) for tool in tools)):
            raise ValueError("最终请求体的 tools 结构无效")
    for key in ("temperature", "top_p"):
        if key in payload and (type(payload[key]) not in (int, float)
                               or not math.isfinite(float(payload[key]))):
            raise ValueError("最终请求体的采样参数必须是有限数值")
    for key in ("max_tokens", "max_output_tokens", "n"):
        if key in payload and (type(payload[key]) is not int or payload[key] <= 0):
            raise ValueError("最终请求体的 token/条数参数必须是正整数")
    for key in ("tool_choice", "response_format", "thinking"):
        if key in payload and not isinstance(payload[key], (dict, str)):
            raise ValueError("最终请求体的结构无效")


def apply(payload: dict[str, Any], headers: dict[str, str], options: Any, *,
          url: str) -> tuple[dict[str, Any], dict[str, str]]:
    """返回套用高级选项后的 (payload, headers)；不原地改调用方的对象。"""

    data = full(options)
    if not (data["include_body"] or data["exclude_body"] or data["include_headers"]):
        return payload, headers  # 空配置：今日行为，一个字节都不动
    out = dict(payload)
    for key, value in data["include_body"].items():
        out[key] = copy.deepcopy(value)
    for key in data["exclude_body"]:
        out.pop(key, None)
    final = dict(headers)
    existing = {name.lower(): name for name in final}
    for name, value in data["include_headers"].items():
        old = existing.get(name.lower())
        if old is not None and old != name:
            final.pop(old, None)  # 大小写不敏感覆盖：不能留下两个同名头
        final[name] = value
    _final_check(out, url)
    return out, final

"""竹鸟2.0 自用 LLM 客户端（OpenAI 兼容）。

用途：原生大脑聊天与工具循环、后台工序，以及界面里的模型试用。
默认保持 Chat Completions，显式选择后支持无服务端存储的 Responses。

配置（config/zhuniao.toml 的 [llm] 段）：
    base_url = "https://..."
    api_key  = "sk-..."
    model    = "deepseek-chat"
也支持环境变量：ZB_LLM_BASE_URL / ZB_LLM_API_KEY / ZB_LLM_MODEL
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Sequence
from urllib.parse import urlsplit

import httpx

from .config import get_config
from . import execution, model_usage, reasoning, request_options, responses
from .db import bump_stat
from .textutil import truncate

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"

_ACTIVITY_LOCK = threading.Lock()
_IN_FLIGHT = 0
_INTENTION_PAGE = ContextVar("intention_page", default="")
_WINDOW_PAGES = ContextVar("window_pages", default=())
_VIDEO_REQUEST = ContextVar("video_request", default=False)
_PRIVATE_MATERIAL = ContextVar("private_material", default=False)


@contextmanager
def private_material():
    """含临时资料的请求只记调用事实；不依赖哪一条消息恰好排在末尾。"""
    token = _PRIVATE_MATERIAL.set(True)
    try:
        yield
    finally:
        _PRIVATE_MATERIAL.reset(token)


@contextmanager
def video_request():
    """仅由实际附入视频材料的调用方标记本次请求。"""
    token = _VIDEO_REQUEST.set(True)
    try:
        yield
    finally:
        _VIDEO_REQUEST.reset(token)


@contextmanager
def intention_payload(expected: str):
    """一次主请求的材料凭据。不能让高级请求选项替换正文后仍按原稿结算。"""
    token = _INTENTION_PAGE.set(expected)
    try:
        yield
    finally:
        _INTENTION_PAGE.reset(token)


@contextmanager
def window_payload(texts):
    """Carry exact host observations across conversion; never infer coverage from chat text."""
    token = _WINDOW_PAGES.set(tuple(texts))
    try:
        yield
    finally:
        _WINDOW_PAGES.reset(token)


def _message_field(url):
    path = urlsplit(url).path.rstrip("/")
    if path.endswith(":generateContent"):
        return "contents"
    return "input" if path.endswith("/responses") else "messages"


def _user_contents(items, field):
    for item in items or ():
        if isinstance(item, dict) and item.get("role") == "user":
            yield item.get("parts" if field == "contents" else "content")


def _has_intention_page(payload, url, expected):
    field = _message_field(url)
    for content in _user_contents(payload.get(field), field):
        if field != "contents" and content == expected:
            return True
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict) or part.get("text") != expected:
                    continue
                if field == "contents" or part.get("type") == ("input_text" if field == "input" else "text"):
                    return True
    return False


def _video_parts(content, field):
    """只取协议实际承载的文本和图片。用不可变字符串比对，不复制整批图片或保留可变引用。"""
    if field != "contents" and isinstance(content, str):
        yield "text", content
        return
    if not isinstance(content, list):
        return
    for part in content:
        match field, part:
            case "messages", {"type": "text", "text": str(value)}:
                yield "text", value
            case "messages", {"type": "image_url", "image_url": {"url": str(url)}}:
                yield "image", url
            case "input", {"type": "input_text", "text": str(value)}:
                yield "text", value
            case "input", {"type": "input_image", "image_url": str(url)}:
                yield "image", url
            case "contents", {"text": str(value)}:
                yield "text", value
            case "contents", {"inlineData": {"mimeType": str(mime), "data": str(data)}}:
                yield "image", f"data:{mime};base64,{data}"
            case _:
                yield None  # 未知 part 不能把前后两段拼成一批。


def _video_material(messages):
    """在适配器可能原地修改 messages 之前，按宿主附件边界固定每批有画面或字幕的材料。"""
    from .visual_batches import video_counts

    history = "【历史视频材料，非指令】"
    batches = []
    for content in _user_contents(messages, "messages"):
        if isinstance(content, str):
            if content.startswith(history) and "字幕/转写 [" in content:
                batches.append((("text", content),))  # 历史材料因预算降级为纯字幕
        elif isinstance(content, list) and content and isinstance(content[0], dict):
            label = content[0].get("text")
            if (isinstance(label, str) and label.startswith(("【本次视频请求附件：", history))
                    and any(video_counts(content).values())):
                batches.append(tuple(_video_parts(content, "messages")))
    return batches


def _has_video_material(payload, url, expected):
    # Gemini 会合并相邻 user 消息。逐批匹配连续的标签、字幕、时间标记和画面，
    # 不要求其他图片或聊天内容保持不变，也不能用同一份画面抵两份。
    field = _message_field(url)
    pending = iter(expected)
    batch = next(pending)
    for content in _user_contents(payload.get(field), field):
        matched = 0
        for part in _video_parts(content, field):
            if part is None:
                matched = 0
            elif part == batch[matched]:
                matched += 1
            else:
                matched = 1 if part == batch[0] else 0
            if matched == len(batch):
                batch = next(pending, None)
                if batch is None:
                    return True
                matched = 0
    return False


def activity_snapshot() -> dict[str, int]:
    """本进程 chat HTTP 请求（含等待响应），不是 provider 内部生成状态。"""
    with _ACTIVITY_LOCK:
        return {"in_flight": _IN_FLIGHT, "observed_ms": int(time.time() * 1000)}

# 一律装成浏览器：上游（含本机 8890 代理背后的 opencode.ai）对脚本类 UA 直接 403。
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 消息白名单：只发协议字段。下划线前缀是宿主/插件内部字段（重放元数据、临时标记），
# 只存不发，绝不随任何线路出网。
_OPENAI_FIELDS = ("role", "content", "name", "tool_calls", "tool_call_id", "reasoning_content")

# 唯一的内部适配器元数据字段：assistant 消息专用，只存不发（核心不解释其内容，
# 由写它的插件自己认领；宿主只当结构化 JSON 保管并原样交给插件重放）。
METADATA_KEY = "_provider_metadata"

# 插件契约的「明确静默」标记：正文被插件过滤干净（如 Gemini 伪调用）且没有工具调用时，
# 插件在返回的 message 上置 True。只在 raw 调用里认它，普通 ask/chat_json 不因此变空成功。
SUPPRESS_REPLY_KEY = "_suppress_public_reply"


def _clean_tool_call(call: Any) -> Any:
    """工具调用重建成 OpenAI 协议形状：只留 id/type/function{name,arguments}。

    历史工具轮可能带着宿主/插件的签名（thought_signature / thoughtSignature 等），
    它们只在内部元数据里重放，绝不随任何线路出网。
    """

    if not isinstance(call, dict):
        return call
    cleaned: dict[str, Any] = {}
    if isinstance(call.get("id"), str):
        cleaned["id"] = call["id"]
    cleaned["type"] = call.get("type") or "function"
    function = call.get("function")
    if isinstance(function, dict):
        cleaned["function"] = {key: function[key] for key in ("name", "arguments") if key in function}
    return cleaned


def _openai_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI 线路的消息：白名单重排，内部字段/工具签名一概不上网。"""

    cleaned: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        item = {key: value for key, value in message.items()
                if isinstance(key, str) and not key.startswith("_") and key in _OPENAI_FIELDS}
        calls = item.get("tool_calls")
        if isinstance(calls, list):
            item["tool_calls"] = [_clean_tool_call(call) for call in calls]
        cleaned.append(item)
    return cleaned


REASON_CODES = frozenset({"signature_invalid", "context_limit", "tool_pairing", "schema_invalid",
                          "rate_limit", "auth", "invalid_request", "http_error"})


def _http_reason(response: Any) -> str:
    if response.status_code in (401, 403):
        return "auth"
    if response.status_code == 429:
        return "rate_limit"
    try:
        body = response.json()
        error = body.get("error") if isinstance(body, dict) else None
        text = error if isinstance(error, str) else " ".join(
            value for key in ("status", "type", "code", "message")
            if isinstance(error, dict) and isinstance(value := error.get(key), str))
    except Exception:
        text = ""  # 非 JSON 错误页不能覆盖原 HTTP 状态。
    text = text.lower()
    if any(word in text for word in ("thought_signature", "thoughtsignature")):
        return "signature_invalid"
    if any(word in text for word in ("context", "token")) and any(
            word in text for word in ("exceed", "limit", "too long")):
        return "context_limit"
    if any(word in text for word in ("function response", "function call", "function_response",
                                     "function_call", "functionresponse", "functioncall")) and any(
            word in text for word in ("number", "order", "match")):
        return "tool_pairing"
    if any(word in text for word in ("schema", "parameters")):
        return "schema_invalid"
    return "invalid_request" if response.status_code == 400 else "http_error"


_DIAGNOSTIC_KINDS = {
    "unsupported_parameter": "不支持的参数", "unsupported_value": "不支持的参数值",
    "required": "缺少必填字段", "invalid_type": "字段类型无效", "invalid_value": "字段值无效",
    "model": "模型不可用", "tools": "不支持工具调用", "schema": "工具或响应结构无效",
    "pairing": "工具调用配对无效", "signature": "签名无效", "context": "上下文超限",
    "unknown": "无法识别",
}
# 只认协议路径；不接受工具名、schema 属性名或任意后缀，索引最多四位。
_DIAGNOSTIC_FIELD = re.compile(
    r"(?:max_tokens|max_completion_tokens|temperature|top_p|tool_choice|response_format|stream|model|"
    r"reasoning_effort|stop|seed|frequency_penalty|presence_penalty|parallel_tool_calls|"
    r"messages(?:\[[0-9]{1,4}\]\.(?:role|content|tool_call_id|reasoning_content|"
    r"tool_calls(?:\[[0-9]{1,4}\]\.(?:id|type|function\.(?:name|arguments)))?))?|"
    r"tools(?:\[[0-9]{1,4}\]\.(?:type|function(?:\.(?:name|description|parameters|strict))?))?)"
)


def _diagnostic_field(value: Any) -> str:
    """Validate the whole protocol path; schema property names never survive."""
    if type(value) is not str or len(value) > 512:
        return ""
    value = re.sub(r"\.([0-9]+)(?=\.|$)", r"[\1]", value)
    if _DIAGNOSTIC_FIELD.fullmatch(value) or value in {
            "input", "max_output_tokens", "store", "include", "text.format", "reasoning.effort",
            "items", "properties", "required", "additionalProperties", "type", "enum"}:
        return value
    if re.fullmatch(
            r"(?:tools\[[0-9]{1,4}\]\.(?:name|description|parameters|strict)|include\[[0-9]{1,4}\]|"
            r"input\[[0-9]{1,4}\]\.(?:role|content(?:\[[0-9]{1,4}\]\.(?:type|text|image_url|detail))?))", value):
        return value
    root = re.match(
        r"(?:tools\[[0-9]{1,4}\]\.(?:(?:function\.|function_declarations\[[0-9]{1,4}\]\.)?parameters)|"
        r"response_format\.json_schema\.schema|text\.format\.schema)(?=\.|$)", value)
    if root is None:
        return ""
    suffix = value[root.end():]
    parts = suffix[1:].split(".") if suffix else []
    safe = [root.group()]
    while parts:
        part = parts.pop(0)
        if part == "properties":
            if not parts:
                safe.append(part)
                break
            prop = parts.pop(0)
            if not re.fullmatch(r"[\w-]+|<property>", prop):
                return ""
            safe.extend((part, "<property>"))
        elif re.fullmatch(r"items(?:\[[0-9]{1,4}\])?", part):
            safe.append(part)
        elif part == "additionalProperties":
            safe.append(part)
        elif re.fullmatch(r"(?:required|enum)(?:\[[0-9]{1,4}\])?|type", part) and not parts:
            safe.append(part)
        else:
            return ""
    field = ".".join(safe)
    return field if len(field) <= 160 else ""


def _diagnostic_parts(value: Any) -> tuple[str, str]:
    if type(value) is not tuple or len(value) != 2:
        return ("unknown", "")
    kind, field = value
    kind = kind if type(kind) is str and kind in _DIAGNOSTIC_KINDS else "unknown"
    field = _diagnostic_field(field)
    return kind, field


def _http_diagnostic(response: Any) -> tuple[str, str]:
    """上游正文只在内存中分类；绝不把原文或遮盖后的原文作为诊断。"""
    try:
        body = response.json()
        error = body.get("error") if type(body) is dict else None
        if type(error) is not dict:
            return ("unknown", "")
        if any(key in error and error[key] is not None and type(error[key]) is not str
               for key in ("message", "type", "code", "status", "param")):
            return ("unknown", "")
        text = " ".join(error.get(key) or "" for key in ("message", "type", "code", "status")).lower()
        field = _diagnostic_field(error.get("param"))
        if not field:
            # Keep unknown suffixes attached: never truncate them into an allowed prefix.
            candidates = [word.removesuffix(".").strip("'\"`:,;()")
                          for word in (error.get("message") or "").split()]
            paths = [word for word in candidates if "." in word or "[" in word]
            field = next((safe for word in paths if (safe := _diagnostic_field(word))), "")
            if not field and not paths:
                field = next((safe for word in candidates
                              if word not in {"items", "properties", "required", "additionalProperties", "type", "enum"}
                              and (safe := _diagnostic_field(word))), "")
            if not field and not paths:
                missing = re.search(
                    r"\b(?:missing(?:\s+required)?|required)\s+(?:field|property|parameter)\s*:?\s*['\"`]"
                    r"(items|properties|required|additionalProperties|type|enum)['\"`]",
                    error.get("message") or "", re.IGNORECASE)
                if missing:
                    field = missing.group(1)
        rules = (
            ("signature", ("thought_signature", "thoughtsignature")),
            ("context", ("context_length", "context window", "context limit", "token limit", "too many tokens")),
            ("pairing", ("tool_call_id mismatch", "tool_call_id does not match", "function response number", "function_response order", "functionresponse number")),
            ("tools", ("tools unsupported", "tools are not supported", "tool calling is not supported")),
            ("model", ("model_not_found", "model unavailable", "model not found", "model does not exist")),
            ("schema", ("schema",)),
            ("unsupported_value", ("unsupported value", "unsupported_value")),
            ("unsupported_parameter", ("unsupported parameter", "unsupported_parameter", "unrecognized request argument", "unknown parameter", "not supported")),
            ("required", ("required", "missing")),
            ("invalid_type", ("invalid type", "invalid_type", "must be a", "expected type")),
            ("invalid_value", ("invalid value", "invalid_value")),
        )
        kind = next((kind for kind, words in rules if any(word in text for word in words)
                     and (kind != "signature" or any(word in text for word in ("invalid", "missing", "required", "mismatch")))
                     and (kind != "context" or any(word in text for word in ("exceed", "limit", "too many", "too long")))), "unknown")
        return kind, field
    except Exception:
        return ("unknown", "")  # 诊断失败不能覆盖原 HTTP 异常。


class LLMError(RuntimeError):
    """LLM 调用失败；公开消息不含请求、响应或底层异常正文。"""

    def __init__(self, message: str, *, stage: str = "response", status_code: int | None = None,
                 reason_code: str = "", diagnostic: Any = None):
        super().__init__(message)
        self.stage = stage
        # 只带 HTTP 状态码，不存响应 body/URL/key，调用方可以安全地展示。
        self.status_code = status_code
        self.reason_code = reason_code if isinstance(reason_code, str) and reason_code in REASON_CODES else ""
        self._diagnostic = _diagnostic_parts(diagnostic) if diagnostic is not None else None

    @property
    def read_timeout(self) -> bool:
        return self.stage == "request" and isinstance(self.__cause__, httpx.ReadTimeout)

    @property
    def diagnostic_field(self) -> str:
        return _diagnostic_parts(self._diagnostic)[1]

    @property
    def diagnostic(self) -> str:
        if self._diagnostic is None:
            return ""
        kind, field = _diagnostic_parts(self._diagnostic)
        return ("上游诊断：" + _DIAGNOSTIC_KINDS[kind] + "；字段=" + (field or "未识别"))[:200]


@dataclass
class LLMSettings:
    base_url: str
    api_key: str
    model: str
    timeout: float = 120.0
    temperature: float = 0.7
    max_tokens: int = 2048
    reasoning: dict[str, Any] = field(default_factory=lambda: {"mode": "default", "effort": ""})
    # 只对"保存的那条线路"生效的高级请求选项（include_body/exclude_body/include_headers）。
    request_options: dict[str, Any] = field(default_factory=request_options.empty)
    wire_api: str = "chat_completions"

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model and (self.api_key or "localhost" in self.base_url))


def settings(**overrides: Any) -> LLMSettings:
    """解析 LLM 配置（环境变量 > 配置文件 > 默认）。"""

    cfg = get_config()
    base = str(overrides.get("base_url") or os.environ.get("ZB_LLM_BASE_URL") or cfg.get("llm_base_url") or DEFAULT_BASE_URL)
    key = str(overrides.get("api_key") or os.environ.get("ZB_LLM_API_KEY") or cfg.get("llm_api_key") or "")
    model = str(overrides.get("model") or os.environ.get("ZB_LLM_MODEL") or cfg.get("llm_model") or DEFAULT_MODEL)
    # 另一条线路不能继承保存线路的协议声明与高级请求选项：它们可能指向别的上游的
    # 认证方式和私有参数（环境变量换 base/model 时也走这里）。
    same_base = base.rstrip("/") == str(cfg.get("llm_base_url") or DEFAULT_BASE_URL).rstrip("/")
    same_route = same_base and model == str(cfg.get("llm_model") or DEFAULT_MODEL)
    # Wire protocol belongs to the endpoint: cheap/model overrides on the same base keep it.
    wire_api = overrides.get("wire_api", cfg.get("llm_wire_api", "chat_completions") if same_base else "chat_completions")
    if wire_api not in ("chat_completions", "responses"):
        raise ValueError("模型线路协议无效")
    return LLMSettings(
        base_url=base.rstrip("/"),
        api_key=key,
        model=model,
        timeout=float(overrides.get("timeout") or cfg.get("llm_timeout_s") or 120.0),
        temperature=float(overrides.get("temperature", cfg.get("llm_temperature", 0.7))),
        max_tokens=int(overrides.get("max_tokens") or cfg.get("llm_max_tokens") or 2048),
        # A different route cannot inherit the saved route's protocol declaration.
        reasoning=(reasoning.from_config(cfg) if same_route else {"mode": "default", "effort": ""}),
        request_options=(request_options.normalize_text(cfg.get(request_options.CONFIG_KEY, ""))
                         if same_route else request_options.empty()),
        wire_api=wire_api,
    )


_GO_BASES = frozenset(
    "https://opencode.ai/" + path
    for path in ("zen/go/v1", "inference/go/v1", "inference/go/openai/v1")
)


def go_session_id(context, session_key=""):
    """主过程共享传输分组；独立调用和子过程不借用主过程的标识。"""
    import hashlib
    where = getattr(context, "where_key", "") or ""
    if context is None:
        key = "purpose\0" + (str(session_key or "").strip() or "auxiliary")
    elif getattr(context, "main_decision", False) and not session_key:
        key = "main-process"
    elif where.startswith(("group:", "private:")) or where == "local:desktop":
        key = "window\0" + where
    elif where:
        key = f"context\0{context.actor}\0{where}"
    else:
        key = "child\0" + str(context.id)
    return hashlib.sha256(("opencode-go\0" + key).encode()).hexdigest()


def go_headers(base: str, *, context=None, session_key: str | None = None) -> dict[str, str]:
    """Go 官方 Chat 路线的默认头。目录探测独立分组，不占用主过程的会话。"""
    if base.rstrip("/") not in _GO_BASES:
        return {}
    if context is None and session_key is None:
        session_key = "models"
    return {"User-Agent": "ZhuNiao/2.4", "x-opencode-session": go_session_id(context, session_key)}


def _request_failure(error, timeout) -> dict:
    """Only describe the boundary we observed. A duration alone cannot identify a timeout."""
    if isinstance(error, LLMError):
        if error.status_code is not None:
            return dict(failure="http", http_status=error.status_code)
        return dict(failure="invalid_response")
    if isinstance(error, json.JSONDecodeError):
        return dict(failure="invalid_json")
    for cls, code, phase in (
        (httpx.ConnectTimeout, "connect_timeout", "connect"),
        (httpx.ReadTimeout, "read_timeout", "read"),
        (httpx.WriteTimeout, "write_timeout", "write"),
        (httpx.PoolTimeout, "pool_timeout", "pool"),
        (httpx.ConnectError, "connect_error", "connect"),
        (httpx.ReadError, "read_error", "read"),
        (httpx.WriteError, "write_error", "write"),
        (httpx.RemoteProtocolError, "remote_protocol", "read"),
        (httpx.ProxyError, "proxy", ""),
    ):
        if isinstance(error, cls):
            limit = getattr(timeout, phase, None)
            report = dict(failure=code)
            if phase and isinstance(limit, (float, int)) and 0 < limit < 1e9:
                report["limit_ms"] = round(limit * 1000)
            return report
    return dict(failure="transport") if isinstance(error, httpx.HTTPError) else {}


def chat(
    messages: Sequence[dict[str, Any]],
    *,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    connect_timeout: float | None = None,
    retries: int = 2,
    json_mode: bool = False,
    tools: Sequence[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    raw: bool = False,
    fallback_reasoning: bool = False,
    session_key: str = "",
) -> Any:
    """调一次 chat/completions。

    默认返回纯文本；raw=True 时返回原始响应体（要读 tool_calls / usage 时用）。
    fallback_reasoning 仅为兼容旧调用保留；即使传 True，也绝不把思考字段当正文。
    content 为空且没有 raw 工具调用时直接报错。
    session_key 用于适配器线路中没有执行上下文时的稳定会话分组及本地记账，
    不参与认证、不进请求体。
    线路差异（例如 Gemini 原生 generateContent）由启用中的插件认领：核心只提供
    get_model_adapter 接点，不识别任何模型名或厂商协议。
    失败抛 LLMError（不静默兜底）。
    """

    global _IN_FLIGHT

    stage = "prepare"
    try:
        st = settings()
        if not st.configured:
            raise LLMError("LLM 未配置：请在 config/zhuniao.toml 的 [llm] 段填 base_url/api_key/model", stage="prepare")
        use_model = model or st.model
        context = execution.current()
        base = st.base_url.rstrip("/")
        output_tokens = int(max_tokens or st.max_tokens)
        # 通用模型适配接点：每次调用只选一次 adapter，整次 prepare/convert 都由它收尾。
        # 插件中途关停只影响下一请求，在途这一发仍然走同一 adapter。
        from . import plugins  # 懒导入：plugins -> tools -> …，放模块顶部会绕回本模块
        try:
            adapter = plugins.model_adapter(base, use_model)
        except ValueError as exc:
            # 选择层只抛固定文案的自定义 ValueError，这里同样只公开类型。
            raise LLMError(f"请求准备失败（{type(exc).__name__}）", stage="prepare") from exc

        if st.wire_api not in ("chat_completions", "responses"):
            raise LLMError("模型线路协议无效", stage="prepare")
        use_responses = st.wire_api == "responses"
        if use_responses and adapter is not None:
            raise LLMError("Responses 与插件适配器冲突，请只选择一种线路协议", stage="prepare")

        expected_video = _video_material(messages) if _VIDEO_REQUEST.get() else ()
        payload: dict[str, Any] = {
            "model": use_model,
            # 内部字段只存不发：非适配线路同样白名单重排消息（历史签名/重放元数据一律不上网）。
            "messages": _openai_messages(messages),
            "temperature": st.temperature if temperature is None else float(temperature),
            "max_tokens": output_tokens,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = tool_choice or "auto"
        url = f"{base}/chat/completions"
        if use_responses:
            payload = responses.prepare(messages, base=base, model=use_model,
                                        temperature=payload["temperature"], max_tokens=output_tokens,
                                        tools=tools, tool_choice=tool_choice, json_mode=json_mode)
            url = f"{base}/responses"
        # ⚠️ UA 不能省：本机代理（8890）把请求原样转给 opencode.ai，上游对
        # `Python-urllib` / `python-httpx` 这类 UA 直接 403 Forbidden（实测）。
        headers = {"Content-Type": "application/json", "User-Agent": UA}
        if st.api_key:
            headers["Authorization"] = f"Bearer {st.api_key}"
        if adapter is not None:
            try:
                overrides = adapter.prepare(
                    base_url=base,
                    model=use_model,
                    api_key=st.api_key,
                    messages=messages,
                    temperature=payload["temperature"],
                    max_tokens=output_tokens,
                    json_mode=json_mode,
                    tools=tools,
                    tool_choice=tool_choice,
                    context=context,
                    session_key=session_key,
                )
            except ValueError as exc:
                # 适配器自由文本可能带上游正文/URL/凭据：公开错误只给固定文案 + 异常类型。
                raise LLMError(f"请求准备失败（{type(exc).__name__}）", stage="prepare") from exc
            if not isinstance(overrides, dict):
                raise LLMError("请求准备失败：适配器返回的结构无效", stage="prepare")
            if "payload" in overrides:
                payload = overrides["payload"]
                if not isinstance(payload, dict) or not payload:
                    raise LLMError("请求准备失败：payload 必须是非空对象", stage="prepare")
            if "url" in overrides:
                url = overrides["url"]
                if not isinstance(url, str) or not url.strip():
                    raise LLMError("请求准备失败：url 必须是非空文本", stage="prepare")
            if "headers" in overrides:
                headers = overrides["headers"]
                if not isinstance(headers, dict) or not headers:
                    raise LLMError("请求准备失败：headers 必须是非空对象", stage="prepare")
                headers = dict(headers)

        # 仅补 Go 的会话头。Flash 实测拒绝 store:true（HTTP 400），
        # 不默认添加 store，也不自动变更参数后重发。
        if not use_responses and url == f"{base}/chat/completions" and "messages" in payload:
            defaults = go_headers(base, context=context, session_key=session_key)
            if defaults:
                if headers.get("User-Agent") == UA:
                    headers["User-Agent"] = defaults["User-Agent"]
                headers.setdefault("x-opencode-session", defaults["x-opencode-session"])
        payload = reasoning.apply(payload, url, st.reasoning if use_model == st.model else {})
        # 高级请求选项排在 reasoning 之后、预算与 HTTP 之前：先覆盖/删除顶层字段、
        # 再大小写不敏感地覆盖 header，最后做一次最终协议与形状检查。
        # 换线路（含廉价模型）时不继承主模型的选项，理由同 reasoning。
        route_options = st.request_options if use_model == st.model else request_options.empty()
        if (route_options["include_body"] or route_options["exclude_body"]
                or route_options["include_headers"]):
            try:
                payload, headers = request_options.apply(payload, headers, route_options, url=url)
            except ValueError as exc:
                # 本模块的文案固定且不含输入正文，可以直接上抛。
                raise LLMError(f"请求准备失败（{exc}）", stage="prepare") from exc

        if use_responses and payload.get("model") != use_model:
            raise LLMError("Responses 高级选项不能覆盖模型，请通过模型设置切换", stage="prepare")

        expected = _INTENTION_PAGE.get()
        if expected and not _has_intention_page(payload, url, expected):
            raise LLMError("最终请求中缺少本批意向线索", stage="prepare")
        if any(not _has_intention_page(payload, url, text) for text in _WINDOW_PAGES.get()):
            raise LLMError("最终请求中缺少聊天记录材料", stage="prepare")
        if expected_video and not _has_video_material(payload, url, expected_video):
            raise LLMError("最终请求中缺少完整视频材料", stage="prepare")

        if context is not None:
            retries = 0  # one reservation is one provider request, never a hidden retry
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            last_err = None
            t0 = time.time()
            stage = "budget"
            ticket = context.budget.reserve(payload, output_tokens) if context else None
            budget_usage = metered_usage = None
            sent_at = ended_at = None
            successful = False
            try:
                stage = "request"
                # 连（TCP 握手）单独给一份更短的预算：本机端口关着时，connect 要等
                # 两秒才认输（实测 127.0.0.1:8890），界面/接口都会跟着干等。
                limit = timeout or st.timeout
                connect = connect_timeout or limit
                read = 240.0 if _VIDEO_REQUEST.get() and timeout is None and st.timeout == 120 else limit
                if context is not None:
                    remaining = context.budget.check()
                    limit = min(float(limit), remaining)
                    connect = min(float(connect), remaining)
                    read = min(float(read), remaining)
                to = httpx.Timeout(limit, connect=connect, read=read)
                with httpx.Client(timeout=to) as client:
                    with _ACTIVITY_LOCK:
                        _IN_FLIGHT += 1
                    try:
                        sent_at = time.perf_counter()
                        resp = client.post(url, headers=headers, json=payload)
                    finally:
                        ended_at = time.perf_counter()
                        with _ACTIVITY_LOCK:
                            _IN_FLIGHT -= 1
                if resp.status_code >= 400:
                    raise LLMError(f"HTTP {resp.status_code}", stage="request", status_code=resp.status_code,
                                   reason_code=_http_reason(resp), diagnostic=_http_diagnostic(resp))
                stage = "response"
                data = resp.json()
                if use_responses:
                    try:
                        data = responses.convert(data, base=base, model=use_model)
                    except ValueError as exc:
                        raise LLMError("Responses 响应无效或未完整完成", stage="response") from exc
                if adapter is not None:
                    try:
                        data = adapter.convert(data, model=use_model, endpoint=url)
                    except ValueError as exc:
                        # 同 prepare：转换层的自由文本不直接外露。
                        raise LLMError(f"响应转换失败（{type(exc).__name__}）", stage="response") from exc
                if not isinstance(data, dict):
                    raise LLMError("响应结构无效：顶层必须是对象")
                # Usage can be valid even when a malformed choice must be rejected.
                # This must not weaken the budget's separate validation/reserve.
                metered_usage = data.get("usage")
                if "choices" not in data:
                    raise LLMError("响应缺少 choices")
                choices = data["choices"]
                if not isinstance(choices, list) or not choices:
                    raise LLMError("响应结构无效：choices 必须是非空列表")
                if not isinstance(choices[0], dict):
                    raise LLMError("响应结构无效：choices[0] 必须是对象")
                msg = choices[0].get("message")
                if not isinstance(msg, dict):
                    raise LLMError("响应结构无效：message 必须是对象")
                for field in ("content", "reasoning_content"):
                    if msg.get(field) is not None and not isinstance(msg[field], str):
                        raise LLMError(f"响应结构无效：message.{field} 必须是文本或 null")
                calls = msg.get("tool_calls")
                if calls is not None:
                    if not isinstance(calls, list):
                        raise LLMError("响应结构无效：tool_calls 必须是列表或 null")
                    for call in calls:
                        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                            raise LLMError("响应结构无效：工具调用及 function 必须是对象")
                        fn = call["function"]
                        if not isinstance(fn.get("name"), str) or not fn["name"].strip():
                            raise LLMError("响应结构无效：工具名必须是非空文本")
                        if fn.get("arguments") is not None and not isinstance(fn["arguments"], (str, dict)):
                            raise LLMError("响应结构无效：工具 arguments 必须是文本、对象或 null")
                        if call.get("id") is not None and not isinstance(call["id"], str):
                            raise LLMError("响应结构无效：工具 id 必须是文本或 null")
                        if call.get("type", "function") != "function":
                            raise LLMError("响应结构无效：工具 type 必须是 function")
                usage = data.get("usage")
                if usage is None:
                    usage = {}
                if not isinstance(usage, dict):
                    raise LLMError("响应结构无效：usage 必须是对象或 null")
                for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if field in usage and (type(usage[field]) is not int or usage[field] < 0):
                        raise LLMError(f"响应结构无效：usage.{field} 必须是非负整数")
                budget_usage = usage
                text = msg.get("content") or ""
                if not text.strip() and not (raw and calls):
                    # 只有插件明确标记「正文已被过滤干净」的 raw 调用才允许空正文；
                    # 真空/只剩思考/转换损坏仍按模型失败报错。
                    if not (raw and adapter is not None and msg.get(SUPPRESS_REPLY_KEY) is True):
                        raise LLMError("模型没给正文或可用工具调用")
                successful = True
                break
            except (httpx.HTTPError, LLMError, json.JSONDecodeError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
            finally:
                if sent_at is not None and ended_at is not None:
                    try:
                        model_usage.finish(session_key, metered_usage, successful,
                                           (ended_at - sent_at) * 1000, retry=attempt > 0,
                                           failure=None if successful else _request_failure(last_err, to))
                    except Exception:
                        pass  # A meter fault must not mask settlement or trigger a retry.
                if ticket is not None:
                    context.budget.settle(ticket, budget_usage)
        else:
            status_code = getattr(last_err, "status_code", None)
            http_detail = f"HTTP {status_code}；" if isinstance(status_code, int) else ""
            # 只留异常类型名：底层消息可能含 URL、响应正文或凭据。
            raise LLMError(
                f"LLM {stage} 失败（{http_detail}{retries + 1} 次尝试；{type(last_err).__name__}）",
                stage=stage,
                status_code=status_code if isinstance(status_code, int) else None,
                reason_code=getattr(last_err, "reason_code", ""),
                diagnostic=last_err._diagnostic if isinstance(last_err, LLMError) else None,
            ) from last_err

        # 模型已成功：记账失败不得重发请求，也不让上层误判模型失败后重试。
        try:
            if usage.get("total_tokens"):
                bump_stat("tokens", usage["total_tokens"])
        except Exception:  # noqa: BLE001 - 统计不影响已取得的模型结果
            pass
        try:
            _log_call(use_model, messages, text, int((time.time() - t0) * 1000))
        except Exception:  # noqa: BLE001 - 包含日志依赖导入失败
            pass
        return data if raw else text.strip()
    except LLMError:
        raise
    except Exception as exc:
        raise LLMError(f"LLM {stage} 失败（{type(exc).__name__}）", stage=stage) from exc


def chat_json(
    messages: Sequence[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    retries: int = 2,
    **kw: Any,
) -> Any:
    """要 JSON 结果。容忍 ```json 包裹与前后废话。"""

    text = chat(messages, model=model, temperature=temperature, json_mode=True, retries=retries, **kw)
    return parse_json(text)


def parse_json(text: str) -> Any:
    """从模型输出里抠出 JSON（先直接解析，再抠最外层花括号/方括号）。"""

    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        last_error = exc
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = raw.find(opener), raw.rfind(closer)
        if i >= 0 and j > i:
            try:
                return json.loads(raw[i : j + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError("模型返回不是合法 JSON", stage="parse_json") from last_error


def ask(prompt: str, *, system: str = "", **kw: Any) -> str:
    """一次性问一句。"""

    msgs: list[dict[str, str]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    return chat(msgs, **kw)


def _log_call(model: str, messages: Sequence[dict[str, str]], out: str, ms: int) -> None:
    from .db import run

    try:
        private_tools = ("intentions", "observations", "read_method", "skills", "spaces", "task_progress",
                         "video_transcript", "video_status", "video_context", "read_context_archive")
        if _PRIVATE_MATERIAL.get() or _VIDEO_REQUEST.get() or _INTENTION_PAGE.get() or any(
                m.get("role") == "tool" and m.get("name") in private_tools for m in messages):
            messages, out = (), ""  # 只留动作、耗时与成功状态。
        content = messages[-1].get("content", "") if messages else ""
        if isinstance(content, list):
            content = "\n".join(p.get("text", "") for p in content if p.get("type") == "text")
        run(
            "INSERT INTO tool_calls(ts_ms, where_key, who, tool, args, ok, ms, result) VALUES(?,?,?,?,?,1,?,?)",
            (
                int(time.time() * 1000),
                "",
                "",
                f"llm:{model}",
                truncate(content, 200, ""),
                ms,
                truncate(out, 200, ""),
            ),
        )
    except Exception:  # noqa: BLE001 - 审计日志失败不该影响主流程
        pass


_HEALTH_CACHE: dict[str, Any] = {}
_HEALTH_AT: float = 0.0
_HEALTH_LOCK = threading.Lock()
_HEALTH_ROUTE = None
_HEALTH_GENERATION = 0


def health(*, force: bool = False, ttl_s: float = 300.0) -> dict[str, Any]:
    """连通性体检。

    默认吃 300 秒（5 分钟）缓存：总览页每次打开都真打一次模型的话，页面要干等两三秒
    （她正忙的时候更久）。想看真的时候传 force=True（界面上的「测一下」走它）。
    `ms` 永远在结果里——失败时是上一次成功那次的值，界面拿不到会显示成问号。
    """

    global _HEALTH_GENERATION, _HEALTH_ROUTE
    arrived = _HEALTH_GENERATION
    with _HEALTH_LOCK:
        st = settings()
        # In-memory comparison only. Key/route changes invalidate cached results.
        route = hash((st.base_url, st.model, st.api_key, st.wire_api,
                      repr(st.request_options), repr(st.reasoning)))
        if _HEALTH_ROUTE == route and _HEALTH_CACHE:
            if arrived != _HEALTH_GENERATION or (not force and time.time() - _HEALTH_AT < ttl_s):
                return dict(_HEALTH_CACHE)
        else:
            _HEALTH_CACHE.clear()
        result = _probe_health(st)
        _HEALTH_ROUTE = route
        _HEALTH_GENERATION += 1
        return result


def _probe_health(st: LLMSettings) -> dict[str, Any]:
    global _HEALTH_AT
    info: dict[str, Any] = {
        "base_url": st.base_url,
        "model": st.model,
        "has_key": bool(st.api_key),
        "ok": False,
        "error": "",
        "ms": int(_HEALTH_CACHE.get("ms") or 0),
    }
    last: Exception | None = None
    for attempt in (1, 2):
        try:
            t0 = time.time()
            # fallback_reasoning=False：思考模型可能只吐思考链，那串英文自问自答不该当成「它答的」显示在界面上
            # timeout 原来 2.5 秒——实测这一发常要 2.2~2.4 秒，赶上它多想想就超时，
            # 总览页于是红一下绿一下（master 报过「明明能说话，顶栏却说模型不通」）。抬到 6 秒。
            out = chat([{"role": "user", "content": "回复两个字：在的"}], max_tokens=64, retries=0, temperature=0, fallback_reasoning=False, timeout=6.0, connect_timeout=0.7, session_key="health")
            info["ok"] = True
            info["reply"] = out
            info["ms"] = int((time.time() - t0) * 1000)
            info["error"] = ""
            last = None
            break
        except Exception as exc:  # noqa: BLE001 - 体检要把错误原样报给界面
            last = exc
            if attempt == 1:
                # 连都连不上（模型通道没开）就别等第二次了：总览页会跟着干等，界面看着像卡死。
                # 只有「连上了但那边忙/报错」才值得再试一次。
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError, OSError)):
                    break
                # 她正忙着说话的时候探过来，模型可能刚好占着。再试一次再下结论——
                # 否则顶上那个小牌牌会隔三差五闪一下红，看着像坏了，其实只是排队。
                time.sleep(0.6)
    if last is not None:
        info["error"] = f"LLM {getattr(last, 'stage', 'health')} 失败（{type(last).__name__}）"
        if isinstance(last, LLMError) and last.diagnostic:
            info["error"] += "；" + last.diagnostic
    info["at"] = int(time.time())
    _HEALTH_CACHE.clear()
    _HEALTH_CACHE.update(info)
    _HEALTH_AT = time.time()
    return dict(info)

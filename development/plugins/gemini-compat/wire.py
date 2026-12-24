"""opencode.ai Go 端点的线路适配（Gemini generateContent）。

本文件是「Gemini 兼容」插件的线路实现：只做形状转换，不联网、不读配置、不碰数据库。
内部消息始终是 OpenAI chat/completions 形状（brain 的既有协议）；本模块把
Go/Gemini 的请求与响应翻译成那个形状，并把专用提示、伪调用过滤这些只该
发生在 Gemini 线路上的处理限制在本文件内。

Gemini 不支持的东西（远程图片、未知角色/部件）一律抛 ValueError，由宿主
（zhuniao.llm）变成 stage="prepare"/"response" 的 LLMError，绝不静默丢弃。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Sequence
from urllib.parse import quote, urlsplit

GO_HOST = "opencode.ai"
GO_ZEN_PATH = "/zen/go/v1"  # 旧默认，插件 0.1.24 起迁移到下面新路径
GO_INFERENCE_PATH = "/inference/go/v1"  # DSH dsh-opencode-go 0.1.24 新默认
GO_OPENAI_PATH = "/inference/go/openai/v1"
GO_GOOGLE_PATH = "/inference/go/google/v1beta"
GO_PATHS = frozenset({GO_ZEN_PATH, GO_INFERENCE_PATH, GO_OPENAI_PATH, GO_GOOGLE_PATH})
GO_USER_AGENT = "ZhuNiao/2.1"
GEMINI_ENDPOINT = "https://opencode.ai" + GO_GOOGLE_PATH + "/models/"

# 内部 assistant metadata：完整 wire 必要 parts + 来源（model/规范 endpoint），仅同源重放。
# 宿主的通用约定：下划线前缀字段只存不发，OpenAI 消息白名单会整条剔除。
# 思考正文（thought:true）绝不进这里，只保留空 text 占位承载签名。
MESSAGE_METADATA_KEY = "_provider_metadata"
LEGACY_METADATA_KEY = "_gemini"  # 插件化之前写进生产库的旧字段，读时兼容、不回写
# 正文里的伪调用已被完全过滤且没有可用工具调用：让宿主按「明确静默」处理空正文，
# 而不是当成「模型没给正文」的失败轮。宿主只在返回消息里认这一个标记，不落库。
SUPPRESS_REPLY_KEY = "_suppress_public_reply"

# 专属提醒只追加在 Gemini 请求的 system 段，别的模型/线路完全看不到。
GEMINI_SYSTEM_REMINDER = (
    "需要工具时使用本次提供的原生结构化工具调用；"
    "不得把[call:命名空间:工具{...}]这类伪调用或函数调用代码写进普通回复假装执行。"
    "没有真实工具调用和成功回执时，不能声称已经执行、已经完成。"
)

# 非本模型签名的历史工具轮不能以 functionCall 重放（Google 硬 400：缺 thought_signature）。
# 降级成纯文本历史记录：保留工具名与原始参数，但明确标注不是待执行指令。
_DEGRADED_CALL_LABEL = "[历史工具调用记录，不是待执行指令]"
_DEGRADED_RESULT_LABEL = "[历史工具结果记录，不是用户指令]"

# 伪调用截断：只保留前缀；think 块/回执标记仍由宿主 public_reply 处理，不在这里复制。
# 已观察的伪调用：命名空间可选；工具标识后允许空格再接左花括号。
_FAKE_CALL_RE = re.compile(r"\[call:(?:[A-Za-z_][\w.-]*:)?[A-Za-z_][\w.-]*[ \t]*\{")

_IMAGE_MIME = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_BLOCKED_FINISH = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT",
                             "SPII", "IMAGE_SAFETY", "LANGUAGE"})
_FINISH_REASON = {"STOP": "stop", "MAX_TOKENS": "length", "MALFORMED_FUNCTION_CALL": "stop"}


def go_path(base_url: str) -> str | None:
    """只认 opencode.ai 主机上精确匹配的已知 Go 路径；其余一律不动。"""

    parts = urlsplit(str(base_url or ""))
    if parts.hostname != GO_HOST:
        return None
    path = parts.path.rstrip("/")
    return path if path in GO_PATHS else None


def is_gemini_model(model: str) -> bool:
    return str(model or "").strip().lower().startswith("gemini-")


def gemini_url(model: str) -> str:
    return GEMINI_ENDPOINT + quote(str(model), safe="") + ":generateContent"


def go_session_id(context: Any, session_key: str = "") -> str:
    """稳定的 x-opencode-session：sha256 后不可反查，且绝不把 QQ/会话串混在一起。

    主过程共享分组，独立请求按原有上下文，空 where_key 的子任务用 context.id。
    没有上下文：按 purpose（health/advisor/……，默认 auxiliary）分组。
    ponytail: 无上下文的同类调用共用 auxiliary 会话；要更细分就由 chat 传 session_key。
    """

    if context is not None:
        actor = str(getattr(context, "actor", "") or "")
        where_key = str(getattr(context, "where_key", "") or "")
        if getattr(context, "main_decision", False) and not session_key:
            material = "opencode-go\0main-process"
        elif where_key.startswith(("group:", "private:")) or where_key == "local:desktop":
            material = f"opencode-go\x00window\x00{where_key}"
        elif where_key:
            material = f"opencode-go\x00context\x00{actor}\x00{where_key}"
        else:
            material = f"opencode-go\x00child\x00{getattr(context, 'id', '')}"
    else:
        purpose = str(session_key or "").strip() or "auxiliary"
        material = f"opencode-go\x00purpose\x00{purpose}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def go_headers(api_key: str, *, context: Any, session_key: str = "") -> dict[str, str]:
    """Go 线头：真实 UA + 稳定会话；认证仍走既有 Bearer。"""

    headers = {
        "Content-Type": "application/json",
        "User-Agent": GO_USER_AGENT,
        "x-opencode-session": go_session_id(context, session_key),
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def metadata(message: dict[str, Any]) -> Any:
    """读本插件写过的重放元数据；插件化之前的历史用旧字段名，只读兼容。"""

    if MESSAGE_METADATA_KEY in message:
        return message[MESSAGE_METADATA_KEY]
    return message.get(LEGACY_METADATA_KEY)


def public_text(text: Any) -> str:
    """只做 Gemini 专用新逻辑：正文出现伪调用即截断其后内容（只保留前缀）。

    旧通用过滤（think 块、回执标记）仍由宿主 public_reply 处理，不在这里复制；
    工具参数/functionCall 一律不碰，也不自动执行或重试。
    """

    text = str(text or "")
    fence = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            token = stripped[:3]
            fence = "" if fence == token else token if not fence else fence
        elif not fence:
            fake = _fake_call_start(line)
            if fake is not None:
                return (text[:offset] + line[:fake]).rstrip()
        offset += len(line)
    return text


def _fake_call_start(line: str) -> int | None:
    """第一个非成对 inline code 的伪调用起点；未闭合反引号不豁免。"""

    i = 0
    while i < len(line):
        if line[i] == "`":
            run = 1
            while i + run < len(line) and line[i + run] == "`":
                run += 1
            j = i + run
            closing = None
            # ponytail: 病态长行的嵌套反引号扫描是 O(n²)；回复显著变长再改成一次性分词。
            while j < len(line):
                if line[j] == "`":
                    k = j
                    while k < len(line) and line[k] == "`":
                        k += 1
                    if k - j == run:
                        closing = k
                        break
                    j = k
                else:
                    j += 1
            if closing is not None:
                i = closing
                continue
            i += run
            continue
        if _FAKE_CALL_RE.match(line, i):
            return i
        i += 1
    return None


def _with_gemini_system(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """在消息末尾追加一条 system 提醒；只影响本次 Gemini 请求，不改调用方的列表。"""

    return [*messages, {"role": "system", "content": GEMINI_SYSTEM_REMINDER}]


def build_gemini_request(
    *,
    model: str,
    messages: Sequence[dict[str, Any]],
    max_tokens: int,
    temperature: float | None = None,
    json_mode: bool = False,
    tools: Sequence[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """OpenAI 形状 → generateContent 请求体；返回 (payload, 输出 token 上限)。"""

    if not isinstance(model, str) or not model.strip():
        raise ValueError("模型名不能为空")
    if type(max_tokens) is not int or max_tokens < 1:
        raise ValueError("max_tokens 必须是正整数")

    endpoint = gemini_url(model)
    system, contents = _contents(_with_gemini_system(messages), model=model, endpoint=endpoint)
    generation: dict[str, Any] = {"maxOutputTokens": max_tokens}
    payload: dict[str, Any] = {"contents": contents, "generationConfig": generation}
    if system:
        payload["systemInstruction"] = {"parts": system}
    if temperature is not None:
        generation["temperature"] = float(temperature)
    if json_mode:
        generation["responseMimeType"] = "application/json"
    declarations = _declarations(tools)
    if declarations:
        payload["tools"] = [{"functionDeclarations": declarations}]
        if tool_choice is not None:
            payload["toolConfig"] = _tool_config(tool_choice, {d["name"] for d in declarations})
    return payload, max_tokens


def convert_response(data: Any, *, model: str, endpoint: str) -> dict[str, Any]:
    """generateContent 响应 → OpenAI chat/completions 响应。

    thought 文本只用来判断「只有思考」，绝不进入 content，也绝不进 _gemini.parts。
    _gemini 保存可原样重放的非思考 parts（含空 text 占位上的签名），供同源下一轮使用。
    """

    if not isinstance(data, dict):
        raise ValueError("响应结构无效：顶层必须是对象")
    feedback = data.get("promptFeedback")
    if feedback is not None:
        if not isinstance(feedback, dict):
            raise ValueError("响应结构无效：promptFeedback 必须是对象")
        if feedback.get("blockReason"):
            # 动态原因可能是上游/安全策略字符串，公开错误只给固定文案。
            raise ValueError("响应被阻止（安全或内容策略）")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("响应缺少 candidates")
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        raise ValueError("响应结构无效：candidates[0] 必须是对象")
    finish = candidate.get("finishReason")
    if isinstance(finish, str) and finish in _BLOCKED_FINISH:
        raise ValueError("响应被阻止（安全或内容策略）")
    content = candidate.get("content")
    if content is None:
        parts: list[Any] = []
    elif not isinstance(content, dict):
        raise ValueError("响应结构无效：content 必须是对象或 null")
    else:
        parts = content.get("parts") or []
        if not isinstance(parts, list):
            raise ValueError("响应结构无效：content.parts 必须是列表")

    entries: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    saw_thought = False
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            raise ValueError("响应结构无效：parts 里必须是对象")
        if part.get("thought") is True:
            saw_thought = True  # 只用于判断；思考正文绝不转存、绝不外泄
            signature = _signature(part)
            if signature:
                # 思考正文不落库；只留空 text 占位把签名带回（Google 是否接受该占位无实机验证）。
                entries.append({"wire": {"text": "", "thoughtSignature": signature}})
            continue
        if "functionCall" in part:
            call, wire = _tool_call(part, index)
            calls.append(call)
            entries.append({"wire": wire})
        elif "text" in part:
            text = part.get("text")
            if not isinstance(text, str):
                raise ValueError("响应结构无效：text 必须是文本")
            entries.append({"text": text, "signature": _signature(part)})
        else:
            raise ValueError("响应包含不支持的部件（如内联多媒体），未擅自当正文")

    # 伪调用可能跨 part，必须在「全部普通正文拼接后」截断一次（只保留前缀），
    # 再把保留长度按各 text part 扣减回去，并同步写回用于重放的 parts 文本
    # （签名、functionCall 不动），否则下一轮签名重放会把已遮挡的伪调用重新喂给模型。
    plain = [entry["text"] for entry in entries if "text" in entry]
    joined = "".join(plain)
    filtered = public_text(joined) if joined else ""
    keep = len(filtered)
    kept: list[str] = []
    for raw in plain:
        kept.append(raw[:keep])
        keep = max(0, keep - len(raw))
    kept_iter = iter(kept)
    texts: list[str] = []
    wire_parts: list[dict[str, Any]] = []
    for entry in entries:
        if "wire" in entry:
            wire_parts.append(entry["wire"])
            continue
        text = next(kept_iter)
        if text or entry["signature"]:
            wire: dict[str, Any] = {"text": text}
            if entry["signature"]:
                wire["thoughtSignature"] = entry["signature"]
            wire_parts.append(wire)
        if text:
            texts.append(text)
    content = "".join(texts)
    suppressed = False
    if not content.strip() and not calls:
        if saw_thought:
            raise ValueError("模型只返回了思考内容，没有正文或工具调用")
        if not joined.strip() or filtered == joined:
            # 纯空白/无正文：保持原错误，不当作「被过滤干净」。
            raise ValueError("响应没有正文或工具调用")
        # 非空正文被伪调用截断干净：明确静默，让宿主别当模型失败。
        suppressed = True

    message = {"role": "assistant", "content": content if content else None}
    if suppressed:
        message["content"] = ""
        message[SUPPRESS_REPLY_KEY] = True
    if calls:
        message["tool_calls"] = calls
    if wire_parts:
        message[MESSAGE_METADATA_KEY] = {"model": model, "endpoint": endpoint, "parts": wire_parts}
    return {
        "choices": [{
            "message": message,
            "finish_reason": "tool_calls" if calls else _FINISH_REASON.get(finish, "stop"),
        }],
        "usage": _usage(data.get("usageMetadata")),
    }


# --------------------------------------------------------------------------
# 内部转换
# --------------------------------------------------------------------------


def _append(contents: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]) -> None:
    if not parts:
        return
    # Go rejects mixed functionResponse/text contents with HTTP 400; keep their boundary.
    if (contents and contents[-1]["role"] == role
            and ("functionResponse" in contents[-1]["parts"][0]) == ("functionResponse" in parts[0])):
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": parts})


def _system_parts(content: Any) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        raise ValueError("system 消息内容必须是文本")
    parts = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
            raise ValueError("system 消息只支持文本")
        if part["text"]:
            parts.append({"text": part["text"]})
    return parts


def _inline_image(part: dict[str, Any]) -> dict[str, Any]:
    image = part.get("image_url")
    url = image.get("url") if isinstance(image, dict) else image
    if not isinstance(url, str) or not url:
        raise ValueError("图片缺少 data URL")
    if not url.startswith("data:"):
        raise ValueError("图片只支持 base64 data URL，不下载远程地址")
    header, sep, data = url.partition(",")
    if not sep or ";base64" not in header.lower():
        raise ValueError("图片 data URL 缺少 base64 编码")
    mime = header[5:].split(";")[0].strip().lower()
    if mime not in _IMAGE_MIME:
        raise ValueError(f"不支持的图片类型：{mime or '空'}")
    if not data.strip():
        raise ValueError("图片 data URL 没有内容")
    return {"inlineData": {"mimeType": mime, "data": data}}


def _content_parts(content: Any, *, role: str) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        raise ValueError(f"{role} 消息内容必须是文本或内容列表")
    parts = []
    for part in content:
        if not isinstance(part, dict):
            raise ValueError(f"{role} 消息的内容项必须是对象")
        kind = part.get("type")
        if kind == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise ValueError("文本内容项缺少文本")
            if text:
                parts.append({"text": text})
        elif kind == "image_url" and role == "user":
            parts.append(_inline_image(part))
        else:
            raise ValueError(f"不支持的{role}消息内容类型：{kind or '空'}")
    return parts


def _signature(part: dict[str, Any]) -> str | None:
    signature = part.get("thoughtSignature")
    if signature is None:
        return None
    if not isinstance(signature, str):
        raise ValueError("签名必须是文本")
    return signature or None


def _tool_response(message: dict[str, Any], calls: dict[str, tuple[str, str | None]]) -> dict[str, Any]:
    call_id = message.get("tool_call_id")
    known = calls.get(call_id) if isinstance(call_id, str) else None
    if known is None:
        fallback = message.get("name")
        name, wire_id = (fallback if isinstance(fallback, str) else ""), None
    else:
        name, wire_id = known
    if not name:
        raise ValueError("工具结果无法对应到已发出的工具调用")
    content = message.get("content")
    if content is None:
        text = ""
    elif isinstance(content, str):
        text = content
    else:
        raise ValueError("工具结果必须是文本")
    response: dict[str, Any] = {"name": name, "response": {"result": text}}
    if wire_id:
        response["id"] = wire_id  # 按原 functionCall.id 映射，并行同名调用不会串结果
    return {"functionResponse": response}


def _replay_parts(
    parts: list[Any],
    *,
    calls: dict[str, tuple[str, str | None]],
    message_calls: Any,
) -> list[dict[str, Any]]:
    """同源元数据的原样重放：只允许 wire 必要字段；思考正文一律拒绝。"""

    if message_calls is not None and not isinstance(message_calls, list):
        raise ValueError("assistant.tool_calls 必须是列表")
    replayed: list[dict[str, Any]] = []
    wire_calls: list[tuple[str, str | None]] = []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("内部 Gemini 元数据无效")
        if part.get("thought") is True:
            raise ValueError("内部 Gemini 元数据含思考正文，已拒绝重放")
        signature = _signature(part)
        if "functionCall" in part:
            function = part["functionCall"]
            if not isinstance(function, dict):
                raise ValueError("内部 Gemini 元数据无效")
            name = function.get("name")
            args = function.get("args", {})
            if not isinstance(name, str) or not name.strip():
                raise ValueError("内部 Gemini 元数据缺少工具名")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ValueError("内部 Gemini 元数据工具参数必须是对象")
            wire_id = function.get("id")
            if wire_id is not None and (not isinstance(wire_id, str) or not wire_id):
                raise ValueError("内部 Gemini 元数据工具 id 无效")
            wire_function: dict[str, Any] = {"name": name, "args": args}
            if wire_id:
                wire_function["id"] = wire_id
            item: dict[str, Any] = {"functionCall": wire_function}
            wire_calls.append((name, wire_id or None))
        elif "text" in part:
            text = part["text"]
            if not isinstance(text, str):
                raise ValueError("内部 Gemini 元数据无效")
            item = {"text": text}
        else:
            raise ValueError("内部 Gemini 元数据含不支持的部件")
        if signature:
            item["thoughtSignature"] = signature
        replayed.append(item)
    if len(wire_calls) != len(message_calls or []):
        raise ValueError("内部 Gemini 元数据与工具调用数量不一致")
    for call, (name, wire_id) in zip(message_calls or [], wire_calls, strict=True):
        call_id = call.get("id") if isinstance(call, dict) else None
        if isinstance(call_id, str) and call_id:
            calls[call_id] = (name, wire_id)
    return replayed


def _degraded_calls(message_calls: list[Any], *, degraded: dict[str, str]) -> list[dict[str, Any]]:
    """旧/跨模型工具调用整组降级为文本历史；记录 call_id→name 供结果同样降级。"""

    parts: list[dict[str, Any]] = []
    for call in message_calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise ValueError("工具调用必须是带 function 的对象")
        function = call["function"]
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工具调用缺少名称")
        arguments = function.get("arguments")
        if arguments is None:
            text = "{}"
        elif isinstance(arguments, str):
            text = arguments
        else:
            text = json.dumps(arguments, ensure_ascii=False)
        parts.append({"text": f"{_DEGRADED_CALL_LABEL} {name}({text})"})
        call_id = call.get("id")
        if isinstance(call_id, str) and call_id:
            degraded[call_id] = name
    return parts


def _degraded_result(message: dict[str, Any], *, call_id: str, name: str) -> dict[str, Any]:
    content = message.get("content")
    if content is None:
        text = ""
    elif isinstance(content, str):
        text = content
    else:
        raise ValueError("工具结果必须是文本")
    return {"text": f"{_DEGRADED_RESULT_LABEL} {name}({call_id}): {text}"}


def _signed_tool_replay(
    message: dict[str, Any],
    *,
    model: str,
    endpoint: str,
    calls: dict[str, tuple[str, str | None]],
) -> list[dict[str, Any]] | None:
    """只有当前 model+endpoint 且整组 functionCall 都带签名的历史才原样重放。"""

    meta = metadata(message)
    if not isinstance(meta, dict):
        return None
    if meta.get("model") != model or meta.get("endpoint") != endpoint:
        return None
    parts = meta.get("parts")
    message_calls = message.get("tool_calls")
    if not isinstance(parts, list) or not parts or not message_calls:
        return None
    wire = [part for part in parts if isinstance(part, dict) and "functionCall" in part]
    if len(wire) != len(message_calls):
        return None
    if any(_signature(part) is None for part in wire):
        return None  # 组内任一调用缺签名 → 整组转文本，保持结果配对一致
    return _replay_parts(parts, calls=calls, message_calls=message_calls)


def _assistant_parts(
    message: dict[str, Any],
    *,
    model: str,
    endpoint: str,
    calls: dict[str, tuple[str, str | None]],
    degraded: dict[str, str],
) -> list[dict[str, Any]]:
    meta = metadata(message)
    message_calls = message.get("tool_calls")
    if message_calls is not None and not isinstance(message_calls, list):
        raise ValueError("assistant.tool_calls 必须是列表")
    if message_calls:
        replayed = _signed_tool_replay(message, model=model, endpoint=endpoint, calls=calls)
        if replayed is not None:
            return replayed
        result = _content_parts(message.get("content"), role="assistant")
        result.extend(_degraded_calls(message_calls, degraded=degraded))
        return result
    if (isinstance(meta, dict) and meta.get("model") == model
            and meta.get("endpoint") == endpoint):
        parts = meta.get("parts")
        if isinstance(parts, list) and parts:
            return _replay_parts(parts, calls=calls, message_calls=None)
    return _content_parts(message.get("content"), role="assistant")


def _contents(
    messages: Sequence[dict[str, Any]], *, model: str, endpoint: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    calls: dict[str, tuple[str, str | None]] = {}
    degraded: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("消息必须是对象")
        role = message.get("role")
        if role == "system":
            system.extend(_system_parts(message.get("content")))
        elif role == "user":
            _append(contents, "user", _content_parts(message.get("content"), role="user"))
        elif role == "assistant":
            parts = _assistant_parts(
                message, model=model, endpoint=endpoint, calls=calls, degraded=degraded)
            _append(contents, "model", parts)
        elif role == "tool":
            call_id = message.get("tool_call_id")
            name = degraded.get(call_id) if isinstance(call_id, str) else None
            if name:
                _append(contents, "user", [_degraded_result(message, call_id=call_id, name=name)])
            else:
                _append(contents, "user", [_tool_response(message, calls)])
        else:
            raise ValueError(f"不支持的消息角色：{role if isinstance(role, str) and role else '空'}")
    if not contents:
        raise ValueError("没有可发送的消息")
    return system, contents


def _declarations(tools: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    declarations = []
    for tool in tools or ():
        if not isinstance(tool, dict):
            raise ValueError("工具定义必须是对象")
        if tool.get("type", "function") != "function":
            raise ValueError("只支持 function 类型的工具")
        function = tool.get("function")
        if not isinstance(function, dict):
            raise ValueError("工具定义缺少 function")
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工具定义缺少名称")
        declaration: dict[str, Any] = {"name": name}
        description = function.get("description")
        if isinstance(description, str) and description:
            declaration["description"] = description
        parameters = function.get("parameters")
        if parameters is not None:
            if not isinstance(parameters, dict):
                raise ValueError("工具 parameters 必须是 JSON schema 对象")
            declaration["parametersJsonSchema"] = parameters
        declarations.append(declaration)
    return declarations


def _tool_config(tool_choice: Any, names: set[str]) -> dict[str, Any]:
    if tool_choice is None or tool_choice == "auto":
        return {"functionCallingConfig": {"mode": "AUTO"}}
    if tool_choice == "none":
        return {"functionCallingConfig": {"mode": "NONE"}}
    if tool_choice == "required":
        return {"functionCallingConfig": {"mode": "ANY"}}
    if isinstance(tool_choice, dict):
        if tool_choice.get("type", "function") != "function":
            raise ValueError("tool_choice 只支持 function")
        function = tool_choice.get("function")
        name = function.get("name") if isinstance(function, dict) else None
    else:
        name = tool_choice
    if not isinstance(name, str) or not name.strip():
        raise ValueError("tool_choice 无法识别")
    if name not in names:
        raise ValueError(f"tool_choice 指定了本轮未提供的工具：{name}")
    return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}


def _tool_call(part: dict[str, Any], index: int) -> tuple[dict[str, Any], dict[str, Any]]:
    function = part.get("functionCall")
    if not isinstance(function, dict):
        raise ValueError("响应结构无效：functionCall 必须是对象")
    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("响应结构无效：工具调用缺少名称")
    arguments = function.get("args")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError("响应结构无效：工具调用 args 必须是对象")
    signature = _signature(part)
    if signature is None:
        function_signature = function.get("thoughtSignature")
        if function_signature is not None:
            if not isinstance(function_signature, str):
                raise ValueError("响应结构无效：thoughtSignature 必须是文本")
            signature = function_signature or None
    wire_id = function.get("id")
    if wire_id is not None and (not isinstance(wire_id, str) or not wire_id):
        raise ValueError("响应结构无效：functionCall.id 必须是非空文本")
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    call: dict[str, Any] = {
        "id": wire_id or f"call_{index}_{digest}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }
    wire_function: dict[str, Any] = {"name": name, "args": arguments}
    if wire_id:
        wire_function["id"] = wire_id
    wire: dict[str, Any] = {"functionCall": wire_function}
    if signature:
        wire["thoughtSignature"] = signature  # 签名只存 _gemini，避免 call 上重复计数
    return call, wire


def _count(meta: dict[str, Any], key: str) -> int | None:
    value = meta.get(key)
    return value if type(value) is int and value >= 0 else None


def _usage(meta: Any) -> dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    prompt = _count(meta, "promptTokenCount")
    total = _count(meta, "totalTokenCount")
    if prompt is None:
        return {"total_tokens": total} if total is not None else {}
    candidates = _count(meta, "candidatesTokenCount")
    thoughts = _count(meta, "thoughtsTokenCount")
    if candidates is None and thoughts is None and total is not None and total >= prompt:
        completion = total - prompt
    else:
        completion = (candidates or 0) + (thoughts or 0)
    usage: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,  # completion 含 thoughts，settle 要求的恒等式成立
    }
    cached = _count(meta, "cachedContentTokenCount")
    if cached is not None and cached <= prompt:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage

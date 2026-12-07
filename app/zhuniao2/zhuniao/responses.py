"""Stateless Responses wire conversion; internal/plugin fields never leave this boundary."""
from __future__ import annotations

from typing import Any

NAMESPACE = "zhuniao.responses.v1"
METADATA_KEY = "_provider_metadata"


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _reasoning(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or item.get("type") != "reasoning" or not _text(item.get("encrypted_content")):
        raise ValueError("Responses encrypted reasoning 结构无效")
    if "id" in item and not _text(item["id"]):
        raise ValueError("Responses reasoning id 无效")
    # Summaries are not replay state and must never become public text.
    return {"type": "reasoning", "summary": [], "encrypted_content": item["encrypted_content"],
            **({"id": item["id"]} if "id" in item else {})}


def input_items(messages, base, model):
    items = []
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("Responses 消息必须是对象")
        role, content = message.get("role"), message.get("content")
        if role == "assistant":
            meta = message.get(METADATA_KEY)
            if (isinstance(meta, dict) and meta.get("namespace") == NAMESPACE
                    and meta.get("base_url") == base.rstrip("/") and meta.get("model") == model):
                replay = meta.get("reasoning")
                if not isinstance(replay, list):
                    raise ValueError("Responses reasoning metadata 无效")
                items.extend(_reasoning(item) for item in replay)
        if role == "tool":
            if not _text(message.get("tool_call_id")) or not isinstance(content, str):
                raise ValueError("Responses 工具回执无效")
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": content})
            continue
        if role not in ("system", "user", "assistant"):
            raise ValueError("Responses 消息角色无效")
        if isinstance(content, str):
            if content or role != "assistant":
                items.append({"role": role, "content": content})
        elif isinstance(content, list) and role == "user":
            parts = []
            for part in content:
                if not isinstance(part, dict):
                    raise ValueError("Responses 消息内容无效")
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append({"type": "input_text", "text": part["text"]})
                elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
                    image = part["image_url"]
                    if not _text(image.get("url")) or image.get("detail", "auto") not in ("auto", "low", "high"):
                        raise ValueError("Responses 图片内容无效")
                    parts.append({"type": "input_image", "image_url": image["url"],
                                  **({"detail": image["detail"]} if "detail" in image else {})})
                else:
                    raise ValueError("Responses 消息内容无效")
            items.append({"role": role, "content": parts})
        elif content is not None:
            raise ValueError("Responses 消息内容无效")
        calls = message.get("tool_calls")
        if calls is not None:
            if role != "assistant" or not isinstance(calls, list):
                raise ValueError("Responses 工具调用无效")
            for call in calls:
                if not isinstance(call, dict) or call.get("type", "function") != "function":
                    raise ValueError("Responses 工具调用无效")
                fn = call.get("function")
                if (not isinstance(fn, dict) or not _text(fn.get("name")) or not _text(call.get("id"))
                        or not isinstance(fn.get("arguments"), str)):
                    raise ValueError("Responses 工具调用无效")
                items.append({"type": "function_call", "call_id": call["id"],
                              "name": fn["name"], "arguments": fn["arguments"]})
    return items


def prepare(messages, *, base, model, temperature, max_tokens, tools, tool_choice, json_mode):
    payload = {"model": model, "input": input_items(messages, base, model), "temperature": temperature,
               "max_output_tokens": max_tokens, "store": False, "stream": False,
               "include": ["reasoning.encrypted_content"]}
    if tools:
        flattened = []
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
                raise ValueError("Responses 工具定义无效")
            fn = tool["function"]
            flattened.append({"type": "function", "strict": False,
                              **{key: fn[key] for key in ("name", "description", "parameters", "strict") if key in fn}})
        payload["tools"] = flattened
        if isinstance(tool_choice, dict):
            fn = tool_choice.get("function")
            if tool_choice.get("type") != "function" or not isinstance(fn, dict) or not _text(fn.get("name")):
                raise ValueError("Responses tool_choice 无效")
            payload["tool_choice"] = {"type": "function", "name": fn["name"]}
        else:
            payload["tool_choice"] = tool_choice or "auto"
    if json_mode:
        payload["text"] = {"format": {"type": "json_object"}}
    validate(payload)
    return payload


def validate(payload):
    """Final Responses shape validation, including advanced top-level replacements."""
    if not _text(payload.get("model")):
        raise ValueError("最终 Responses 请求缺少模型名")
    if payload.get("store") is not False or payload.get("stream") is not False:
        raise ValueError("最终 Responses 请求必须 store:false、stream:false")
    if type(payload.get("max_output_tokens")) is not int or payload["max_output_tokens"] <= 0:
        raise ValueError("最终 Responses 请求缺少有效输出预算")
    if any(key in payload for key in ("messages", "contents", "max_tokens", "response_format", "previous_response_id", "conversation")):
        raise ValueError("最终 Responses 请求含不兼容字段")
    include = payload.get("include")
    if include is not None and (not isinstance(include, list) or not all(isinstance(x, str) for x in include)):
        raise ValueError("最终 Responses 请求的 include 无效")
    items = payload.get("input")
    if not isinstance(items, list) or not items:
        raise ValueError("最终 Responses 请求的 input 无效")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("最终 Responses input item 无效")
        kind = item.get("type", "message")
        if kind == "reasoning":
            _reasoning(item)
            ok = not set(item) - {"id", "type", "summary", "encrypted_content"} and item.get("summary") == []
        elif kind == "function_call":
            ok = (not set(item) - {"type", "call_id", "name", "arguments"}
                  and _text(item.get("call_id")) and _text(item.get("name")) and isinstance(item.get("arguments"), str))
        elif kind == "function_call_output":
            ok = (not set(item) - {"type", "call_id", "output"} and _text(item.get("call_id"))
                  and isinstance(item.get("output"), str))
        elif kind == "message":
            content, role = item.get("content"), item.get("role")
            ok = not set(item) - {"type", "role", "content"} and role in ("system", "user", "assistant")
            if isinstance(content, list):
                ok = ok and role == "user" and bool(content)
                for part in content:
                    if not isinstance(part, dict):
                        ok = False
                        break
                    if part.get("type") == "input_text":
                        ok = ok and not set(part) - {"type", "text"} and isinstance(part.get("text"), str)
                    elif part.get("type") == "input_image":
                        ok = (ok and not set(part) - {"type", "image_url", "detail"} and _text(part.get("image_url"))
                              and part.get("detail", "auto") in ("auto", "low", "high"))
                    else:
                        ok = False
            else:
                ok = ok and isinstance(content, str)
        else:
            ok = False
        if not ok:
            raise ValueError("最终 Responses input item 无效")
    tools = payload.get("tools", [])
    if not isinstance(tools, list):
        raise ValueError("最终 Responses tools 无效")
    for tool in tools:
        if (not isinstance(tool, dict) or tool.get("type") != "function" or not _text(tool.get("name"))
                or ("parameters" in tool and not isinstance(tool["parameters"], dict))
                or ("strict" in tool and type(tool["strict"]) is not bool)
                or ("description" in tool and not isinstance(tool["description"], str))
                or set(tool) - {"type", "name", "parameters", "description", "strict"}):
            raise ValueError("最终 Responses tools 无效")
    choice = payload.get("tool_choice", "auto")
    if not (isinstance(choice, str) and choice in ("auto", "none", "required")):
        if not isinstance(choice, dict) or set(choice) != {"type", "name"} or choice["type"] != "function" or not _text(choice["name"]):
            raise ValueError("最终 Responses tool_choice 无效")
    if "text" in payload:
        text = payload["text"]
        if not isinstance(text, dict) or ("format" in text and not isinstance(text["format"], dict)):
            raise ValueError("最终 Responses text 无效")
        if "verbosity" in text and text["verbosity"] not in ("low", "medium", "high"):
            raise ValueError("最终 Responses text.verbosity 无效")
        fmt = text.get("format", {"type": "text"})
        if fmt.get("type") not in ("text", "json_object", "json_schema"):
            raise ValueError("最终 Responses text.format 无效")
        if fmt["type"] == "json_schema" and (not _text(fmt.get("name")) or not isinstance(fmt.get("schema"), dict)):
            raise ValueError("最终 Responses JSON schema 无效")
    if "reasoning" in payload and not isinstance(payload["reasoning"], dict):
        raise ValueError("最终 Responses reasoning 无效")


def convert(data, *, base, model):
    if not isinstance(data, dict) or data.get("status") != "completed" or data.get("error") is not None:
        # Includes incomplete: partial text/tool arguments must never execute as complete.
        raise ValueError("Responses 响应未完整完成")
    output = data.get("output")
    if not isinstance(output, list):
        raise ValueError("Responses output 无效")
    texts, calls, replay = [], [], []
    for item in output:
        if not isinstance(item, dict):
            raise ValueError("Responses output item 无效")
        kind = item.get("type")
        if kind == "reasoning":
            if item.get("encrypted_content") is not None:
                replay.append(_reasoning(item))
        elif kind == "message":
            if item.get("role") != "assistant" or item.get("status", "completed") != "completed" or not isinstance(item.get("content"), list):
                raise ValueError("Responses message 无效")
            for part in item["content"]:
                if not isinstance(part, dict) or part.get("type") not in ("output_text", "refusal"):
                    raise ValueError("Responses message content 无效")
                value = part.get("text" if part["type"] == "output_text" else "refusal")
                if not isinstance(value, str):
                    raise ValueError("Responses 正文无效")
                texts.append(value)
        elif kind == "function_call":
            if (item.get("status", "completed") != "completed" or not _text(item.get("call_id")) or not _text(item.get("name"))
                    or not isinstance(item.get("arguments"), str)):
                raise ValueError("Responses function_call 无效")
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
        else:
            raise ValueError("Responses output type 无效")
    message = {"role": "assistant", "content": "".join(texts)}
    if calls:
        message["tool_calls"] = calls
    if replay:
        message[METADATA_KEY] = {"namespace": NAMESPACE, "base_url": base.rstrip("/"), "model": model, "reasoning": replay}
    usage = data.get("usage")
    normalized = {}
    if usage is not None:
        if not isinstance(usage, dict):
            raise ValueError("Responses usage 无效")
        for source, target in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"), ("total_tokens", "total_tokens")):
            if source in usage:
                if type(usage[source]) is not int or usage[source] < 0:
                    raise ValueError("Responses usage 无效")
                normalized[target] = usage[source]
        if "total_tokens" not in normalized and "prompt_tokens" in normalized and "completion_tokens" in normalized:
            normalized["total_tokens"] = normalized["prompt_tokens"] + normalized["completion_tokens"]
        for source, target, key in (("input_tokens_details", "prompt_tokens_details", "cached_tokens"),
                                    ("output_tokens_details", "completion_tokens_details", "reasoning_tokens")):
            if source in usage:
                details = usage[source]
                if not isinstance(details, dict):
                    raise ValueError("Responses usage details 无效")
                if key in details:
                    value = details[key]
                    if type(value) is not int or value < 0 or (source == "input_tokens_details" and value > usage.get("input_tokens", value)):
                        raise ValueError("Responses usage details 无效")
                    normalized[target] = {key: value}
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}], "usage": normalized}

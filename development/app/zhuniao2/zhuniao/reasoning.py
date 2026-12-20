"""Explicit upstream protocol declarations; no model-name inference or downgrade."""
from urllib.parse import urlsplit


def normalize(value):
    if not isinstance(value, dict) or set(value) - {"mode", "effort", "budget"}:
        raise ValueError("思考设置无效")
    mode, effort = value.get("mode", "default"), value.get("effort", "")
    levels = {"default": ("",), "openai": ("minimal", "low", "medium", "high", "xhigh"),
              "deepseek": ("off", "low", "high", "max"),
              "gemini-level": ("minimal", "low", "medium", "high"), "gemini-budget": ("",)}
    if not isinstance(mode, str) or mode not in levels or not isinstance(effort, str) or effort not in levels[mode]:
        raise ValueError("思考模式或档位无效")
    if "budget" in value and (type(value["budget"]) is not int or value["budget"] < -1):
        raise ValueError("思考预算必须是 -1 或非负整数")
    result = {"mode": mode, "effort": effort}
    if mode == "gemini-budget":
        if "budget" not in value:
            raise ValueError("思考预算必须是 -1 或非负整数")
        result["budget"] = value["budget"]
    return result


def from_config(cfg):
    return normalize({"mode": cfg.get("llm_reasoning_mode", "default"),
                      "effort": cfg.get("llm_reasoning_effort", ""),
                      "budget": cfg.get("llm_reasoning_budget", -1)})


def apply(payload, url, value):
    """Return final payload without mutating adapter input; default is identity."""
    cfg = normalize(value)
    mode = cfg["mode"]
    if mode == "default":
        return payload
    path = urlsplit(url).path
    gemini = path.endswith(":generateContent") and isinstance(payload.get("contents"), list) and "messages" not in payload
    openai = path.rstrip("/").endswith("/chat/completions") and isinstance(payload.get("messages"), list) and "contents" not in payload
    responses = path.rstrip("/").endswith("/responses") and isinstance(payload.get("input"), list) and "messages" not in payload and "contents" not in payload
    if (mode.startswith("gemini-") and not gemini) or (mode == "deepseek" and not openai) or (mode == "openai" and not (openai or responses)):
        raise ValueError("思考模式与最终请求协议不匹配")
    out = dict(payload)
    if gemini:
        generation = dict(out.get("generationConfig", {}))
        thinking = dict(generation.get("thinkingConfig", {}))
        thinking.pop("thinkingLevel", None)
        thinking.pop("thinkingBudget", None)
        thinking.update({"thinkingLevel": cfg["effort"].upper()} if mode == "gemini-level" else {"thinkingBudget": cfg["budget"]})
        generation["thinkingConfig"] = thinking
        out["generationConfig"] = generation
    elif mode == "openai":
        if responses:
            out["reasoning"] = {"effort": cfg["effort"]}
        else:
            out["reasoning_effort"] = cfg["effort"]
    else:
        off = cfg["effort"] == "off"
        out["thinking"] = {"type": "disabled" if off else "enabled"}
        if off:
            out.pop("reasoning_effort", None)
        else:
            out["reasoning_effort"] = cfg["effort"]
    return out

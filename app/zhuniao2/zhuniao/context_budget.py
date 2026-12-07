"""Local estimates plus cached provider capability discovery; never guess from model IDs."""
import json
import math
import time

_METADATA = {}


def discover(cfg, fetch=None):
    """Read provider /models capabilities only; never infer capacity from an ID."""
    endpoint = str(cfg.get('llm_base_url') or '').rstrip('/')
    model = str(cfg.get('llm_model') or '')
    key = (endpoint, model)
    now = int(time.time()*1000)
    cached = _METADATA.get(key)
    if cached and now-cached[0] < 3600_000:
        return cached[1]
    result = {}
    if not endpoint or not model:
        return result
    try:
        if fetch is None:
            import httpx
            def fetch(url):
                response = httpx.get(url, headers={'Authorization': 'Bearer '+str(cfg.get('llm_api_key') or '')}, timeout=3, follow_redirects=False)
                response.raise_for_status()
                return response.json()
        data = fetch(endpoint+'/models')
        for item in data.get('data', []):
            if item.get('id') != model:
                continue
            limits = item.get('limit') or {}
            window = item.get('context_window') or item.get('context_length') or limits.get('context')
            output = item.get('max_output_tokens') or limits.get('output') or 0
            if type(window) is int and window > 0 and type(output) is int and output >= 0:
                result = dict(llm_context_verified=window, llm_output_verified=output,
                              llm_context_model=model, llm_context_endpoint=endpoint,
                              llm_context_source='provider-models', llm_context_updated_ms=now)
            break
    except Exception:
        pass  # Capability endpoint may expose only IDs; unknown remains bounded.
    _METADATA[key] = (now, result)
    return result


def current_capacity():
    """Read effective route and cached metadata only; safe for status polling."""
    from .config import get_config
    from .llm import settings
    cfg = get_config()
    st = settings()
    values = {key: cfg.get(key) for key in ('llm_context_window', 'llm_context_manual_model', 'llm_context_manual_endpoint', 'llm_context_verified', 'llm_context_model', 'llm_context_endpoint', 'llm_context_source', 'llm_context_updated_ms', 'llm_output_verified', 'llm_context_fallback')}
    values.update(llm_model=st.model, llm_base_url=st.base_url)
    cached = _METADATA.get((st.base_url.rstrip('/'), st.model))
    if cached and int(time.time()*1000)-cached[0] < 3600_000:
        values.update(cached[1])
    return capacity(values)


def _integer(cfg, key, default=0):
    value = cfg.get(key, default)
    if type(value) is not int or value < 0:
        raise ValueError('invalid capacity: '+key)
    return value


def capacity(cfg):
    for name in ('llm_context_verified', 'llm_context_window', 'llm_context_fallback', 'llm_output_verified', 'llm_context_updated_ms'):
        _integer(cfg, name)
    model = str(cfg.get('llm_model') or '')
    endpoint = str(cfg.get('llm_base_url') or '').rstrip('/')
    verified = int(cfg.get('llm_context_verified') or 0) if (cfg.get('llm_context_model') == model and str(cfg.get('llm_context_endpoint') or '').rstrip('/') == endpoint) else 0
    manual = int(cfg.get('llm_context_window') or 0) if (cfg.get('llm_context_manual_model') == model and str(cfg.get('llm_context_manual_endpoint') or '').rstrip('/') == endpoint) else 0
    fallback = max(1024, int(cfg.get('llm_context_fallback') or 500000))
    window = min(manual, verified) if manual and verified else manual or verified or fallback
    return dict(window=window, manual_window=manual, model=model, source=('manual-capped' if manual and verified else
                'manual-unverified' if manual else str(cfg.get('llm_context_source') or 'verified') if verified
                else 'unknown-bounded-fallback'), updated_ms=int(cfg.get('llm_context_updated_ms') or 0),
                output_limit=int(cfg.get('llm_output_verified') or 0) if verified else 0)


def estimate_request(messages, tools, output_tokens, cfg):
    cap = capacity(cfg)
    if type(output_tokens) is not int or output_tokens <= 0:
        raise ValueError('output reserve must be a positive integer')
    images = 0
    def tokens(value):
        nonlocal images
        if isinstance(value, dict):
            if value.get('type') in ('image_url', 'input_image'):
                images += 4096  # ponytail: unknown image dimensions; tune after provider measurements.
                return 0
            return sum(tokens(k) + tokens(v) for k, v in value.items())
        if isinstance(value, list):
            return sum(tokens(v) for v in value)
        text = str(value or '')
        return math.ceil(sum(1 if ord(c) < 128 else 3 for c in text) / 3)
    def message_tokens(message):
        # 只剥离消息顶层的内部下划线字段（只存不发）；嵌套内容（工具 schema 等）照算。
        return tokens({k: v for k, v in message.items() if not str(k).startswith('_')}) + 8
    system = sum(message_tokens(m) for m in messages if m.get('role') == 'system')
    active = sum(message_tokens(m) for m in messages if m.get('role') != 'system')
    tool_cost = tokens(tools or [])
    reserve = min(output_tokens, cap['output_limit']) if cap['output_limit'] else output_tokens
    margin = max(512, math.ceil((system + active + tool_cost + images) * .1))
    total = system + active + tool_cost + images + margin + reserve
    return dict(cap, output_reserve=reserve, system_tokens=system, tools_tokens=tool_cost,
                image_tokens=images, active_tokens=active, safety_tokens=margin,
                input_estimate=total-reserve, total_estimate=total, occupancy=total/cap['window'],
                estimated=True, estimator='utf8-equivalent/3 + framing + 10% margin; image=4096')

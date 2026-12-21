"""Local estimates plus cached provider capability discovery; never guess from model IDs."""
import hashlib
import json
import math
import os
import time
from dataclasses import dataclass

_METADATA = {}
MIN_MARGIN = 512
HINT_PERCENT = 75
TARGET_PERCENT = 60


def needs_hint(metrics):
    return metrics["occupancy"] >= HINT_PERCENT / 100


def request_usage(prompt, cached):
    actual = prompt if type(prompt) is int and prompt >= 0 else None
    hit = cached if type(cached) is int and actual is not None and 0 <= cached <= actual else None
    return {"input_actual": actual, "cached_actual": hit}


class BudgetConflict(ValueError):
    """配置补丁的确定性冲突；只包含可展示的容量数字与改法。"""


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
            from .llm import go_headers
            def fetch(url):
                headers = {'Authorization': 'Bearer '+str(cfg.get('llm_api_key') or ''), **go_headers(endpoint)}
                response = httpx.get(url, headers=headers, timeout=3, follow_redirects=False)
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


def route_id(endpoint: str, model: str) -> str:
    """Opaque identity of the same endpoint/model pair used for manual budgets."""
    route = json.dumps([endpoint.rstrip('/'), model], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(route.encode('utf-8')).hexdigest()


def current_capacity():
    """Read effective route and cached metadata only; safe for status polling."""
    from .config import _CONFIG_LOCK, get_config
    from .llm import settings
    with _CONFIG_LOCK:
        cfg = get_config()
        st = settings()
    return dict(_chat_capacity(cfg, st.base_url, st.model), route_id=route_id(st.base_url, st.model))


def _chat_capacity(cfg, endpoint, model):
    """与聊天预算相同的线路绑定，只取已有的能力缓存，不发发现请求。"""
    values = {key: cfg.get(key) for key in ('llm_context_window', 'llm_context_manual_model', 'llm_context_manual_endpoint', 'llm_context_verified', 'llm_context_model', 'llm_context_endpoint', 'llm_context_source', 'llm_context_updated_ms', 'llm_output_verified', 'llm_context_fallback')}
    values.update(llm_model=model, llm_base_url=endpoint)
    cached = _METADATA.get((endpoint.rstrip('/'), model))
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
    return dict(window=window, manual_window=manual, model=model, hint_percent=HINT_PERCENT,
                target_percent=TARGET_PERCENT, source=('manual-capped' if manual and verified else
                'manual-unverified' if manual else str(cfg.get('llm_context_source') or 'verified') if verified
                else 'unknown-bounded-fallback'), updated_ms=int(cfg.get('llm_context_updated_ms') or 0),
                output_limit=int(cfg.get('llm_output_verified') or 0) if verified else 0)


def _reserve(cap, output_tokens):
    if type(output_tokens) is not int or output_tokens <= 0:
        raise ValueError('output reserve must be a positive integer')
    return min(output_tokens, cap['output_limit']) if cap['output_limit'] else output_tokens


def _fixed_budgets(cfg):
    from .llm import DEFAULT_BASE_URL, DEFAULT_MODEL

    # 候选值尚未发布，不能调用读取旧单例的 llm.settings()。环境优先顺序与它一致。
    endpoint = os.environ.get('ZB_LLM_BASE_URL') or cfg.get('llm_base_url') or DEFAULT_BASE_URL
    model = os.environ.get('ZB_LLM_MODEL') or cfg.get('llm_model') or DEFAULT_MODEL
    output = max(2400, cfg.get('llm_max_tokens'))
    # 自由活动传入 dependencies.config，直接估算配置快照，不享用聊天的临时能力缓存。
    return tuple((cap['window'], _reserve(cap, output))
                 for cap in (capacity(cfg), _chat_capacity(cfg, endpoint, model)))


def validate_budget_patch(current, candidate, patch):
    """只挡住连输出和最小余量都放不下的补丁，不用聊天占用阻挡保存或旧配置加载。"""
    given = {key for key, value in patch.items() if value is not None}
    explicit = given & {'llm_max_tokens', 'llm_context_window'}
    if not explicit and not given.intersection({
        'llm_model', 'llm_base_url', 'llm_context_manual_model', 'llm_context_manual_endpoint',
        'llm_context_verified', 'llm_context_model', 'llm_context_endpoint',
        'llm_output_verified', 'llm_context_fallback',
    }):
        return
    budgets = _fixed_budgets(candidate)
    if not explicit and budgets == _fixed_budgets(current):
        return
    if candidate.get('llm_max_tokens') <= 0:
        raise BudgetConflict('最大输出必须是正整数。')
    for label, (window, reserve) in zip(('自由活动', '聊天'), budgets):
        if reserve + MIN_MARGIN >= window:
            raise BudgetConflict(f'{label}的有效窗口为 {window} token，输出预留 {reserve}，'
                                 f'最少还需 {MIN_MARGIN} 的安全余量，没有空间放入请求。'
                                 '请调低最大输出或调大可用窗口。')


def estimate_request(messages, tools, output_tokens, cfg):
    cap = capacity(cfg)
    reserve = _reserve(cap, output_tokens)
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
    margin = max(MIN_MARGIN, math.ceil((system + active + tool_cost + images) * .1))
    total = system + active + tool_cost + images + margin + reserve
    return dict(cap, output_reserve=reserve, system_tokens=system, tools_tokens=tool_cost,
                image_tokens=images, active_tokens=active, safety_tokens=margin,
                input_estimate=total-reserve, total_estimate=total, occupancy=total/cap['window'],
                estimated=True, estimator='utf8-equivalent/3 + framing + 10% margin; image=4096')


def wire_size(messages):
    """Same units as the final preflight; no safety margin or output counted twice."""
    cost = estimate_request(messages, [], 1, {})
    return cost["active_tokens"] + cost["image_tokens"]


@dataclass(frozen=True)
class Reclaim:
    """Host-only plan: projected positions, not the entire cross-window store."""
    costs: dict[int, int]
    metrics: dict
    where: str
    release_tokens: int = 0

    def select(self, messages, keep, summary_message):
        from .work_context import SUMMARY_HEADER
        m = self.metrics
        total, window = m["total_estimate"], m["window"]
        # Hysteresis: after a cleanup, ordinary conversation can grow again until the next hint.
        goal = self.release_tokens
        if not goal and total * 100 >= window * HINT_PERCENT:
            goal = total - window * TARGET_PERCENT // 100
        prior = total - m["output_reserve"] - m["safety_tokens"]
        visible = sorted(self.costs)
        limit = visible[-keep] if len(visible) >= keep else 0
        added = wire_size([summary_message]) if summary_message else 0
        freed = 0
        selected = []
        index = 0
        remaining = total
        while index < limit and total - remaining < goal:
            start = index
            first = messages[start]
            index += 1
            while index < len(messages) and messages[index]["role"] == "tool":
                index += 1
            group = range(start, index)
            if (index > limit or first["role"] in ("system", "tool") or first.get("archive_ref")
                    or str(first.get("content") or "").startswith(SUMMARY_HEADER)
                    or (first.get("source") or {}).get("kind") == "video_submission_receipt"
                    or not all(i in self.costs for i in group)):
                continue
            freed += sum(self.costs[i] for i in group)
            selected.extend(group)
            raw = max(0, prior - freed + added)
            remaining = raw + max(MIN_MARGIN, math.ceil(raw * .1)) + m["output_reserve"]
        if remaining >= total:
            selected = []
            remaining = total
        stats = {k: m.get(k) for k in (
            "window", "input_estimate", "image_tokens", "system_tokens", "active_tokens", "tools_tokens",
            "output_reserve", "safety_tokens", "total_estimate", "input_actual", "cached_actual")}
        stats.update(trigger="after_hint" if m.get("hint_in_request") else "model",
                     target_percent=TARGET_PERCENT, requested_tokens=goal, remaining_estimate=remaining)
        return selected, stats

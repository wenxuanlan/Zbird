"""Gemini 兼容插件：opencode.ai Go 线路 + Gemini 原生 generateContent。

宿主（zhuniao.plugins）提供唯一接点 get_model_adapter：一次 llm.chat 只选一次
适配器，prepare/convert 由同一个对象收尾。关掉插件后宿主回到通用 OpenAI 行为，
核心不再识别任何 Gemini 模型名或 Go 专用协议。

线路处理边界：
- 四条已知 Go 路由一律认领（用 Go 的 UA/会话头），非 Gemini 模型请求体保持 OpenAI 形状；
- 只有 Gemini 模型才换成 generateContent、追加专用 system 提醒、过滤伪调用。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any


def _load_wire():
    """按文件路径加载同目录 wire.py；只执行模块，不注册进 sys.modules。"""

    spec = importlib.util.spec_from_file_location(
        "zbplugin_gemini_compat_wire", Path(__file__).with_name("wire.py"))
    if spec is None or spec.loader is None:
        raise RuntimeError("加载 wire.py 失败")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wire = _load_wire()


class GeminiAdapter:
    """Go 线路适配器。无状态：模型/端点只用于判断，不当跨请求缓存。"""

    def matches(self, *, base_url: str, model: str) -> bool:
        return wire.go_path(base_url) is not None

    def prepare(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        tools: Any,
        tool_choice: Any,
        context: Any,
        session_key: str,
    ) -> dict[str, Any]:
        headers = wire.go_headers(api_key, context=context, session_key=session_key)
        if not wire.is_gemini_model(model):
            if wire.go_path(base_url) == wire.GO_GOOGLE_PATH:
                raise ValueError("Google 端点只支持 gemini- 模型；已拒绝猜测其它协议")
            # 非 Gemini：只换 Go 线路头，请求体/URL 保持宿主 OpenAI 形状。
            return {"headers": headers}
        payload, _ = wire.build_gemini_request(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            tools=tools,
            tool_choice=tool_choice,
        )
        return {"payload": payload, "url": wire.gemini_url(model), "headers": headers}

    def convert(self, data: Any, *, model: str, endpoint: str) -> Any:
        if not wire.is_gemini_model(model):
            return data  # 非 Gemini 线路原样交给宿主校验
        return wire.convert_response(data, model=model, endpoint=endpoint)


def create(ctx) -> Any:
    """宿主入口：只需暴露 get_model_adapter，不注册工具/页面。"""

    class Plugin:
        def get_model_adapter(self):
            return GeminiAdapter()

    return Plugin()

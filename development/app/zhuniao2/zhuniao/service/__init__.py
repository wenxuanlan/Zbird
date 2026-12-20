"""竹鸟界面后端（驾驶舱）。"""

from __future__ import annotations

__all__ = ["create_app", "main"]


def __getattr__(name: str):  # 惰性导入：没装 fastapi 时也别让整个包 import 失败
    if name in __all__:
        from . import app as _app

        return getattr(_app, name)
    raise AttributeError(name)

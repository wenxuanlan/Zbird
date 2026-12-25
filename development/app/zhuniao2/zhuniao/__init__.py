"""竹鸟2.0 —— 一个长在 MaiBot 上的人格化聊天伙伴。

包结构
    paths      路径解析（get_paths / PATHS）
    config     配置（get_config / load_config / set_config）
    db         SQLite + JSONL 兼容层
    textutil   时间/文本/哈希小工具

命名纪律（踩过坑）：`__init__` 里**不得**导出与子模块同名的函数，
否则 `import zhuniao.config as m` 会静默拿到函数而不是模块。
所以取配置/路径的入口固定叫 get_config / get_paths。
"""

from __future__ import annotations

__version__ = "2.7.0.dev0"
__all__ = [
    "__version__",
    "PATHS",
    "ZbConfig",
    "ZbPaths",
    "get_config",
    "get_paths",
    "load_config",
    "set_config",
]

from .config import ZbConfig, get_config, load_config, set_config
from .paths import PATHS, ZbPaths, get_paths

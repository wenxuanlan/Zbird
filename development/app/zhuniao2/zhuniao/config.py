"""竹鸟2.0 配置。

配置来源（优先级从高到低）：
1. 环境变量（ZB_ 前缀，如 ZB_WEBAPI_PORT）
2. config/zhuniao.toml
3. 当前用户 DPAPI 管理令牌（仅上述两项 token 均空，且默认路径加载时）
4. 本文件内置默认值
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from .paths import ZbPaths, get_paths
from . import request_options as request_options_mod
from .request_options import (
    CONFIG_KEY as REQUEST_OPTIONS_KEY,
    HEADER_CONFIRM_REQUIRED,
    header_change_blocked,
    normalize_text,
    parse_text,
)

DEFAULTS: dict[str, Any] = {
    # ---- 服务端口 ----
    "webapi_host": "127.0.0.1",
    "webapi_port": 7712,
    "webapi_token": "",  # 空 = 不校验（仅绑本机时允许）
    # ---- 主人 ----
    "master_id": "",
    "master_name": "管理员",
    "bot_id": "",
    "bot_name": "竹鸟",
    # ---- 数据库 ----
    "db_busy_timeout_ms": 8000,
    # ---- 记忆 ----
    "short_term_limit": 60,  # 短期记忆每会话保留条数
    "short_term_hours": 72,  # 短期记忆保留小时数
    "recall_limit": 12,  # 单次注入长期记忆条数上限
    "auto_recall_enabled": True,  # 自动回复召回总开关（不影响主动 recall 工具）
    "auto_recall_limit": 7,  # 自动回复主召回条数；heuristic 补充独立配置
    "auto_recall_skip_messages": 5,  # 自动记忆检索后跳过的新消息条数；0=每条检索
    "recall_halflife_hours": 240,  # 召回打分时间衰减半衰期
    # 自然拉起（学内圈 heuristic_injector）：先用模型把当前局面写成一句印象，再拿它
    # 去搜长期记忆。比拿原话直接搜准，但要花一次模型调用——所以带 TTL 和新消息闸门。
    "heuristic_recall_enabled": True,  # 总开关
    "heuristic_impression": True,  # 是否让模型写印象（关掉就退回原话检索）
    "heuristic_recall_limit": 4,  # 一次自然拉起最多想起几条
    "consolidate_min_new": 8,  # 攒够多少条新短期记忆触发一次提炼
    # ---- 记忆向量（抄 MaiBot/A_memorix 的语义召回；通道 = Cloudflare Workers AI）----
    "embedding_enabled": False,
    "person_embedding_enabled": False,  # 人物检索单独授权，还须打开 embedding_enabled；安全模式不复用旧授权
    "embedding_provider": "cloudflare",  # cloudflare | openai（openai 兼容：硅基流动/百炼/ollama 都走这条）
    "embedding_base_url": "",  # provider=openai 时的接口根，例 https://api.siliconflow.cn/v1
    "embedding_account": "",  # CF 账户 id（provider=cloudflare 才用）
    "embedding_key": "",  # CF API 令牌（真值写 config/zhuniao.toml）
    "embedding_model": "@cf/qwen/qwen3-embedding-0.6b",  # 实测胜出（分辨力 0.23 vs bge-m3 0.14）
    "embedding_min_sim": 0.45,  # 语义相似度低于这条线不算「想起」
    "embedding_weight": 2.2,  # 召回打分里语义项的权重（关键词命中满格 ≈ 2.0）
    "embedding_batch": 32,  # 一次请求最多嵌几条
    # ---- 拟人化 ----
    "humanize_enabled": True,
    "typing_ms_per_char": 45,  # 打字速度（毫秒/字）
    "typing_min_ms": 400,
    "typing_max_ms": 4500,
    "split_reply_enabled": True,
    "split_max_parts": 3,  # 一条回复最多拆几段
    # ---- 表情包 ----
    "face_enabled": True,
    "face_score_threshold": 6.0,  # 打分表阈值（10 分制）
    "face_look_gap_min": 30,  # 已退役：仅兼容旧配置，不再调度后台认图
    "face_look_per_turn": 3,  # 已退役：主动视觉不读取此参数
    # ---- 任务 ----
    "task_max_steps": 6,  # 一趟最多推几步
    "task_step_timeout_s": 180,
    "task_max_rounds": 8,
    # ---- 工具 ----
    "workspace_dir": str(get_paths().root / "workspace"),
    "search_engine": "bing",
    "browser_cdp_url": "http://127.0.0.1:9223",  # 已由用户启动的独立浏览器 CDP；不混用网易云 9222
    "filebox_max_mb": 2048,
    "phone_enabled": True,
    "phone_adb_path": "",
    "phone_serial": "",
    "dsh_enabled": True,
    "dsh_bin": "dsh",
    "dsh_node": "",
    "dsh_helper": "",
    "dsh_workspace": str(get_paths().root / "workspace"),
    "dsh_engine": "deepseek",
    "dsh_max_concurrent": 2,
    "dsh_timeout_s": 3600,
    # ---- 追番 ----
    "anime_enabled": True,
    "anime_push_hour": 9,
    "anime_source": "https://api.bgm.tv",
    # ---- 学习 ----
    "learn_enabled": True,
    "impression_study_hour": 23,  # 每日人物印象整理的本机小时（0-23）
    "corpus_daily_cap": 40,
    # 每天自动尝试消化的时刻（本机小时，0-23，可多选，[] 关掉自动）：每个时段最多试一次。
    "consolidate_hours": [9, 14, 18, 23],
    "consolidate_hour": 12,  # 旧版遗留：只留兼容存取，不再参与调度
    "consolidate_max_turns_group": 120,
    "consolidate_max_turns_private": 60,
    "study_min_turns_private": 4,  # 私聊少于这么多条不整理
    "study_min_turns_group": 12,
    "impression_per_person": 3,  # 单人一次最多写几条印象
    "impression_per_person_master": 6,
    # ---- 感应 / 叫醒 ----
    "private_reply_debounce_s": 8.0,  # 私聊尾沿等待（秒）；0=关闭尾沿等待及原尾沿合并，独立积压开关仍有效
    "private_backlog_merge_enabled": False,
    "private_backlog_merge_threshold": 3,
    # ---- 任务续做 ----
    "task_max_open": 3,
    "task_resume_min_idle_min": 20,
    "task_max_resumes": 3,
    "task_aging_days": 7,
    "task_tool_rounds": 30,  # 一步里最多几轮工具调用
    # ---- 署理 ----
    "worker_tick_s": 60,  # 后台署理扫一圈的间隔
    "service_port": 7712,  # 界面服务端口（python -m zhuniao）
    "worker_enabled": True,
    "mute_replies": False,  # 安静模式：她一个字都发不出去（设置页的「说话闸」）
    # ---- 文件取回 / 直发通道（owner_fetch / owner_push）----
    "owner_fetch_max_mb": 200,  # owner_fetch 单次下载上限（MB）
    "owner_push_max_mb": 100,  # owner_push 单个文件上限（MB）
    # ---- QQ 直连（OneBot v11，LLBot 是协议端）----
    "qq_enabled": False,
    "qq_disabled_groups": [],  # 仅停止群收件，不改变发送权限
    "qq_group_participation": [],  # 默认不开启；仅提供本轮参与倾向，不强制回复
    "qq_http_port": 3000,  # LLBot HTTP 接口（发）
    "qq_ws_port": 3001,  # LLBot 正向 WS（收）
    "qq_token": "",  # 与 llbot_token 同义（老键还能读；新代码统一读 llbot_token）
    # ---- 出站限流（被腾讯风控踢过一次的教训）----
    "send_min_gap_ms": 1400,  # 两条消息之间最少隔多久
    "send_rate_private": 18,  # 私聊每分钟最多几条（1.0 参数）
    "send_rate_group": 5,  # 群每分钟最多几条（1.0 参数）
    # ---- 模型 ----
    "llm_base_url": "",
    "llm_api_key": "",
    "llm_model": "deepseek-chat",
    "llm_wire_api": "chat_completions",
    "llm_reasoning_mode": "default",
    "llm_reasoning_effort": "",
    "llm_reasoning_budget": -1,
    "llm_timeout_s": 120,
    "llm_max_tokens": 2048,
    "context_archive_keep_last": 12,  # 手动归档表单偏好，不是自动清理策略
    "work_permission_mode": "read-only",
    "llm_context_window": 0,  # manual local budget, capped by verified provider capacity
    "llm_context_verified": 0,
    "llm_context_source": "unknown",
    "llm_context_model": "",
    "llm_context_endpoint": "",
    "llm_context_manual_model": "",
    "llm_context_manual_endpoint": "",
    "llm_context_updated_ms": 0,
    "llm_output_verified": 0,
    "llm_context_fallback": 500000,
    "llm_temperature": 0.85,
    "llm_cheap_model": "",  # 干杂活用的便宜模型（空=同主模型）
    # ---- 视频：仅操作者配置本地程序/预置模型，不自动安装或下载 ----
    "video_ffmpeg_path": "",
    "video_ffprobe_path": "",
    "video_asr_model_path": "",
    # ---- 运行位置 ----
    "llbot_http": "http://127.0.0.1:3000",  # 共享 QQ HTTP 口；非默认 URL 优先，默认值沿用 qq_http_port
    "llbot_token": "",  # LLBot 的 access_token（真值写进 config/zhuniao.toml）
    # ---- 运行时 ----
    "log_level": "INFO",
    "log_keep_days": 14,
    "timezone": "Asia/Shanghai",
    # 自约和事件只提供单次机会，不依赖自由活动时段，旧配置不自动开启。
    "intention_wake_enabled": False,
    "observation_urls": [],  # 管理端确认的完整 HTTPS 来源；仅用于持续观察。
    # ---- 自由活动（每日固定时段 + 主人临时授权；默认关闭，部署后手动开）----
    "free_activity_enabled": False,
    # 每日固定时段，任意多段，每项 HH:MM-HH:MM（结束早于开始=跨夜）；[] 表示不安排固定时段。
    "free_activity_windows": ["22:00-01:00"],
    "free_activity_start": "22:00",  # 旧单段键，仅历史兼容（读取时折算成 windows）
    "free_activity_end": "01:00",  # 旧单段键；等于 start 折算成空 windows（不启用固定时段）
    "free_activity_timezone": "Asia/Shanghai",  # 显式时区，跨日/夏令时按本地日历算
    "free_activity_step_pause_s": 2,  # 两小轮之间歇几秒
    "free_activity_wrap_timeout_s": 120,  # 收尾总时长上限（秒）
    "free_activity_failure_rest_s": 60,  # 连续出错后歇多久，避免空烧
    "free_activity_temporary_max_minutes": 1440,  # 单次临时授权上限（分钟）
}

_HHMM = r"([01]?\d|2[0-3]):[0-5]\d"
_WINDOW_ITEM = re.compile(_HHMM + "-" + _HHMM)


def _hhmm_minutes(text: Any) -> int | None:
    """HH:MM → 当日分钟；格式不合法返回 None。"""
    if not isinstance(text, str) or not re.fullmatch(_HHMM, text):
        return None
    hour, minute = text.split(":")
    return int(hour) * 60 + int(minute)


def _windows_from_legacy(start: Any, end: Any) -> list[str]:
    """旧单段 start/end 折算成 windows：相等=不启用固定时段。"""
    if _hhmm_minutes(start) is not None and _hhmm_minutes(start) == _hhmm_minutes(end):
        return []
    return [f"{start}-{end}"]


def _compat_windows(raw: dict[str, Any]) -> dict[str, Any]:
    """合成默认值之前辨别显式新键：缺 windows 但有旧 start/end 时折算一项。返回新字典。"""
    if "free_activity_windows" in raw:
        return raw  # 显式 windows（含 []）优先，绝不回退默认
    if "free_activity_start" not in raw and "free_activity_end" not in raw:
        return raw
    start = raw.get("free_activity_start", DEFAULTS["free_activity_start"])
    end = raw.get("free_activity_end", DEFAULTS["free_activity_end"])
    out = dict(raw)
    out["free_activity_windows"] = _windows_from_legacy(start, end)
    return out


def clean_hours(value: Any) -> list[int] | None:
    """合法的小时列表才返回（可在原处改坏前先校验）：0-23 的 int、不重复、允许空表。

    空表就是关掉自动；bool/浮点/字符串/越界/重复一律 None，不悄悄吞掉坏值。
    """

    if type(value) is not list:
        return None
    out: list[int] = []
    for item in value:
        if type(item) is not int or not 0 <= item <= 23 or item in out:
            return None
        out.append(item)
    return out


_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _check_workspace_dir(value: Any) -> None:
    """工作区基址只收本地绝对路径；不要求已存在，也绝不在这里建目录。"""
    if not isinstance(value, str) or not value:
        raise ValueError("配置项 workspace_dir 必须是非空路径")
    text = value
    if text != text.strip():
        raise ValueError("配置项 workspace_dir 不能以空白开头或结尾")
    if "\x00" in text:
        raise ValueError("配置项 workspace_dir 不能含 NUL 字符")
    if text.startswith(("\\\\", "//")) or "://" in text or text.lower().startswith("file:"):
        raise ValueError("配置项 workspace_dir 不能是 UNC/设备路径或 URI")
    # PurePath 会吃掉单独的 . 组件，先按原文拦掉，不悄悄规范化。
    if any(piece in (".", "..") for piece in re.split(r"[\\/]", text)):
        raise ValueError("配置项 workspace_dir 不能含 . 或 .. 组件")
    # 规范 Windows 绝对路径在所有平台都接受（DEFAULTS 在 Linux 上也要能验证通过）；
    # 非 Windows 才额外接受 POSIX 绝对路径，Windows 上 '/foo' 没有盘符，不算本地绝对路径。
    win = PureWindowsPath(text)
    if win.drive and win.is_absolute():
        if win == PureWindowsPath(win.anchor):
            raise ValueError("配置项 workspace_dir 不能是根目录")
        pieces = win.parts[1:]
    elif os.name != "nt" and PurePosixPath(text).is_absolute():
        if str(PurePosixPath(text)) == "/":
            raise ValueError("配置项 workspace_dir 不能是根目录")
        pieces = PurePosixPath(text).parts[1:]
    else:
        if win.drive:
            raise ValueError("配置项 workspace_dir 不能是盘符相对路径")
        raise ValueError("配置项 workspace_dir 必须是绝对路径")
    # 组件沿用文件工具的规则：不许 ..、冒号、尾随空格/点、Windows 保留设备名。
    for piece in pieces:
        if piece in ("..", "."):
            raise ValueError("配置项 workspace_dir 不能含 . 或 .. 组件")
        if ":" in piece:
            raise ValueError("配置项 workspace_dir 的路径组件不能含冒号")
        if piece.endswith((" ", ".")):
            raise ValueError("配置项 workspace_dir 的组件不能以空格或点结尾")
        if piece.split(".")[0].upper() in _RESERVED_NAMES:
            raise ValueError("配置项 workspace_dir 的组件是 Windows 保留设备名")


def observation_url(value: Any) -> bool:
    if (not isinstance(value, str) or not value.startswith("https://")
            or "#" in value or "\\" in value or any(c.isspace() or ord(c) < 32 for c in value)):
        return False
    try:
        url = urlsplit(value)
        return bool(url.hostname and url.username is None and url.port != 0)
    except ValueError:
        return False


def validate_config(values: dict[str, Any]) -> None:
    """验证有效快照，不转换类型；未知旧键/隐藏键保留，patch 另行拒绝新未知键。

    数量、时长、容量非负（0 的禁用/回退语义保留），不设臆测的资源上限。
    None 仅在 patch 中沿用“不修改”；直接保存/加载的已知键不得为 None。
    """
    effective = DEFAULTS | values
    for key, default in DEFAULTS.items():
        value = effective[key]
        kind = type(default)
        if (type(value) not in (int, float) if kind is float else type(value) is not kind):
            raise ValueError(f"配置项 {key} 必须是 {kind.__name__}")
        if kind not in (int, float):
            continue
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"配置项 {key} 必须是有限数值")
        low, high = 0, None
        if key == "auto_recall_limit":
            low = 1
        elif key == "llm_reasoning_budget":
            low = -1
        elif key == "embedding_min_sim":  # embedding.cosine：余弦相似度
            low, high = -1, 1
        elif key in {"anime_push_hour", "consolidate_hour", "impression_study_hour"}:
            high = 23
        elif key in {"webapi_port", "service_port", "qq_http_port", "qq_ws_port"}:
            # 服务监听口允许 0（系统分配）；QQ 出站目标端口不能为 0。
            low, high = (1 if key.startswith("qq_") else 0), 65535
        elif key == "context_archive_keep_last":
            low, high = 2, 200
        elif key == "face_score_threshold":  # DEFAULTS 中注明的 10 分制
            high = 10
        if value < low or (high is not None and value > high):
            raise ValueError(f"配置项 {key} 超出范围 [{low}, {high if high is not None else '∞'}]")
    if effective["work_permission_mode"] not in ("read-only", "workspace-write", "danger-full-access"):
        raise ValueError("配置项 work_permission_mode 必须是合法权限档位")
    if effective["llm_wire_api"] not in ("chat_completions", "responses"):
        raise ValueError("配置项 llm_wire_api 必须是 chat_completions 或 responses")
    from .reasoning import from_config
    from_config(effective)
    groups = effective["qq_disabled_groups"]
    if any(type(gid) is not str or not re.fullmatch(r"[1-9][0-9]*", gid) for gid in groups):
        raise ValueError("配置项 qq_disabled_groups 必须是 canonical 正数字字符串列表")
    if len(groups) != len(set(groups)):
        raise ValueError("配置项 qq_disabled_groups 不得重复")
    participation_ids = set()
    for item in effective["qq_group_participation"]:
        if type(item) is not dict or set(item) != {"id", "enabled", "probability"}:
            raise ValueError("配置项 qq_group_participation 只接受 id/enabled/probability 记录")
        gid, enabled, probability = item["id"], item["enabled"], item["probability"]
        if type(gid) is not str or not re.fullmatch(r"[1-9][0-9]*", gid) or gid in participation_ids:
            raise ValueError("配置项 qq_group_participation 群 ID 必须是唯一 canonical 正数字字符串")
        if type(enabled) is not bool or type(probability) not in (int, float) or not 0 <= probability <= 100 or not math.isfinite(probability):
            raise ValueError("配置项 qq_group_participation 必须含 enabled bool 和 0-100 有限 probability 数值")
        participation_ids.add(gid)
    _check_workspace_dir(effective["workspace_dir"])
    if not all(observation_url(value) for value in effective["observation_urls"]):
        raise ValueError("observation_urls 须为完整的 HTTPS 地址列表，不含账号信息或片段。")
    if clean_hours(effective["consolidate_hours"]) is None:
        raise ValueError("配置项 consolidate_hours 必须是 0-23 的小时整数列表（不重复、非空项不许是 bool/小数/字符串）")
    # humanize.typing_delay_ms 的闭区间。
    if effective["typing_min_ms"] > effective["typing_max_ms"]:
        raise ValueError("typing_min_ms 不得大于 typing_max_ms")
    # ---- 自由活动：时刻格式、时区合法性、硬上限 ----
    for key in ("free_activity_start", "free_activity_end"):
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", str(effective[key] or "")):
            raise ValueError(f"配置项 {key} 必须是 HH:MM（00:00-23:59）")
    for index, item in enumerate(effective["free_activity_windows"], 1):
        if not isinstance(item, str) or not _WINDOW_ITEM.fullmatch(item):
            raise ValueError(f"配置项 free_activity_windows 第 {index} 段必须是 HH:MM-HH:MM（00:00-23:59）")
        begin, _, finish = item.partition("-")
        if _hhmm_minutes(begin) == _hhmm_minutes(finish):
            raise ValueError(
                f"配置项 free_activity_windows 第 {index} 段开始与结束相同（零时长）；"
                "不安排固定时段请用空列表 []"
            )
    from zoneinfo import ZoneInfo

    try:
        ZoneInfo(str(effective["free_activity_timezone"] or ""))
    except Exception:
        raise ValueError("配置项 free_activity_timezone 不是合法时区（例：Asia/Shanghai）") from None
    if effective["free_activity_temporary_max_minutes"] < 1:
        raise ValueError("配置项 free_activity_temporary_max_minutes 至少 1 分钟")
    # 高级请求选项故意不进 DEFAULTS（否则会随设置页的默认值/公开视图一起出门），
    # 所以类型和结构在这里单独过一遍。
    normalize_text(effective.get(REQUEST_OPTIONS_KEY, ""))


_ENV_MAP = {
    "ZB_WEBAPI_HOST": "webapi_host",
    "ZB_WEBAPI_PORT": ("webapi_port", int),
    "ZB_WEBAPI_TOKEN": "webapi_token",
    "ZB_MASTER_ID": "master_id",
    "ZB_BOT_ID": "bot_id",
    "ZB_BOT_NAME": "bot_name",
    "ZB_DB_FILE": None,  # 单独处理
    "ZB_LOG_LEVEL": "log_level",
}


@dataclass
class ZbConfig:
    """运行期配置（不可变语义，改动用 with_overrides 生成新对象）。"""

    values: dict[str, Any] = field(default_factory=lambda: dict(DEFAULTS))
    paths: ZbPaths = field(default_factory=get_paths)
    source: str = "defaults"

    # ---- 读取 ----
    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, DEFAULTS.get(key, default))

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def __getattr__(self, key: str) -> Any:
        """允许 cfg.task_max_open 这种属性式读取（省掉一堆 .get 噪音）。

        只在正常属性查不到时触发；私有名一律抛 AttributeError，
        免得 dataclass / copy / pickle 的探测把配置当字典乱翻。
        """

        if key.startswith("_"):
            raise AttributeError(key)
        values = self.__dict__.get("values") or {}
        if key in values:
            return values[key]
        if key in DEFAULTS:
            return DEFAULTS[key]
        raise AttributeError(f"没有这个配置项：{key}")

    def as_dict(self) -> dict[str, Any]:
        return dict(self.values)

    def with_overrides(self, **kw: Any) -> "ZbConfig":
        merged = dict(self.values)
        given = {k: v for k, v in kw.items() if v is not None}
        merged.update(given)
        # 只改旧 start/end 时同步折算 windows（显式 windows 补丁优先，含 []）。
        if "free_activity_windows" not in given and (
            "free_activity_start" in given or "free_activity_end" in given
        ):
            merged["free_activity_windows"] = _windows_from_legacy(
                merged.get("free_activity_start", DEFAULTS["free_activity_start"]),
                merged.get("free_activity_end", DEFAULTS["free_activity_end"]),
            )
        return replace(self, values=merged)

    # ---- 常用快捷 ----
    @property
    def master_id(self) -> str:
        return str(self.get("master_id"))

    @property
    def bot_name(self) -> str:
        return str(self.get("bot_name"))

    @property
    def db_file(self) -> Path:
        override = self.values.get("db_file")
        return Path(override) if override else self.paths.db_file


def load_toml(path: Path) -> dict[str, Any]:
    """读 TOML；缺文件返回空 dict，坏文件直接抛（不许静默兜底）。"""

    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _flatten(raw: dict[str, Any]) -> dict[str, Any]:
    """允许 [section] 分组也允许平铺；分组名会作为前缀。

    例如 [humanize] enabled = true  ->  humanize_enabled = true
    """

    out: dict[str, Any] = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            for k2, v2 in v.items():
                if isinstance(v2, dict):
                    out[f"{k}_{k2}"] = v2
                else:
                    out[f"{k}_{k2}"] = v2
        else:
            out[k] = v
    return out


def load_config(
    config_file: Path | None = None,
    *,
    zb_paths: ZbPaths | None = None,
    env: dict[str, str] | None = None,
    web_token_reader: Callable[[], str] | None = None,
) -> ZbConfig:
    """按优先级合成配置。"""

    p = zb_paths or get_paths()
    env = dict(os.environ if env is None else env)
    values = dict(DEFAULTS)
    values.update(workspace_dir=str(p.root / "workspace"), dsh_workspace=str(p.root / "workspace"))

    cfg_path = config_file or (p.config_dir / "zhuniao.toml")
    file_values = _compat_windows(_flatten(load_toml(cfg_path)))
    values.update(file_values)

    source = f"defaults+{cfg_path.name}" if file_values else "defaults"

    for env_key, target in _ENV_MAP.items():
        if env_key not in env:
            continue
        raw = env[env_key]
        if env_key == "ZB_WEBAPI_TOKEN" and not raw:
            continue  # Empty environment does not erase an existing file token.
        if target is None:
            values["db_file"] = raw
            source += "+env"
            continue
        if isinstance(target, tuple):
            name, caster = target
            try:
                values[name] = caster(raw)
            except ValueError as exc:
                raise ValueError(f"环境配置 {env_key} 必须是整数") from exc
        else:
            values[target] = raw
        source += "+env"

    validate_config(values)
    if env.get("ZB_WEBAPI_TOKEN"):
        values["_web_token_env"] = True
    # Explicit paths isolate fixtures/custom roots from this user's production secret.
    if not values["webapi_token"]:
        if web_token_reader is None and zb_paths is None and config_file is None:
            from .web_token import automatic
            web_token_reader = automatic
        if web_token_reader is not None:
            token = web_token_reader()  # Damaged ciphertext must abort, never anonymous.
            if token:
                values["webapi_token"] = token
                values["_web_token_sidecar"] = True
                source += "+local-auth"
    return ZbConfig(values=values, paths=p, source=source)


_CONFIG: ZbConfig | None = None
# patch -> save/get/set 会重入；同一把锁也保护显式重载和测试注入。
_CONFIG_LOCK = threading.RLock()

# ---- 生命周期修订号：换根就让旧文件执行上下文整代失效 ----
# 只活在内存里，不落盘；A→B→A 也会 +2，旧 generation 不会因“变回原根”复活。
_LIFECYCLE = ("work_permission_mode", "workspace_dir")
_REVISION = 1
_OBSERVATION_REVISION = 1


def observation_revision() -> int:
    """仅观察作业使用；撤销后立即恢复也不能复活旧响应，不影响普通文件权限。"""
    with _CONFIG_LOCK:
        return _OBSERVATION_REVISION


def _bump(before: ZbConfig | None, after: ZbConfig | None) -> None:
    global _REVISION, _OBSERVATION_REVISION
    if after is None or (before is not None and any(
            before.get(k) != after.get(k) for k in ("intention_wake_enabled", "observation_urls"))):
        _OBSERVATION_REVISION += 1
    if after is None:  # 重置单例也要换代，旧选择不能复活
        _REVISION += 1
        return
    if before is not None and any(before.get(k) != after.get(k) for k in _LIFECYCLE):
        _REVISION += 1


@dataclass(frozen=True)
class ConfigState:
    revision: int
    mode: str
    workspace: str


@contextmanager
def hold_workspace_config() -> Iterator[ConfigState]:
    """持配置锁取稳定快照；yield 期间配置不会换根。"""

    global _CONFIG
    with _CONFIG_LOCK:
        if _CONFIG is None:
            _CONFIG = load_config()
        cfg = _CONFIG
        yield ConfigState(_REVISION, str(cfg.get("work_permission_mode")),
                          str(cfg.get("workspace_dir") or DEFAULTS["workspace_dir"]))


def get_config(reload: bool = False) -> ZbConfig:
    """全局配置单例。

    函数名不能叫 `config`：那会覆盖包属性 `zhuniao.config`（子模块），
    让 `import zhuniao.config as m; m._CONFIG = None` 静默失效。禁止同名遮蔽。
    """

    global _CONFIG
    with _CONFIG_LOCK:
        if _CONFIG is None or reload:
            before = _CONFIG
            loaded = load_config()
            _bump(before, loaded)
            _CONFIG = loaded
        return _CONFIG


def set_config(cfg: ZbConfig | dict[str, Any] | None) -> None:
    """显式注入/重置；兼容测试使用的部分字典，校验成功才发布。"""

    global _CONFIG
    with _CONFIG_LOCK:
        if isinstance(cfg, dict):
            cfg = ZbConfig(values=DEFAULTS | _compat_windows(cfg))
        if cfg is not None:
            if not isinstance(cfg, ZbConfig):
                raise ValueError("配置快照必须是 ZbConfig 或 dict")
            validate_config(cfg.values)
        _bump(_CONFIG, cfg)
        _CONFIG = cfg


# --------------------------------------------------------------------------
# 落盘（界面上改配置要能存下来）
# --------------------------------------------------------------------------


def toml_value(v: Any) -> str:
    """把 Python 值写成 TOML 字面量（只支持我们要用的几种）。"""

    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(json.dumps(str(k), ensure_ascii=False) + " = " + toml_value(x) for k, x in v.items()) + " }"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def save_config(values: dict[str, Any] | None = None, *, config_file: Path | None = None) -> Path:
    """把配置写到 <config>/zhuniao.toml（平铺键，加载器会读回来）。

    写显式传入的那份；未传时写当前单例的全部值（都过滤隐藏键）。
    patch_config 负责筛选非默认项。本函数仅存盘，不发布新的单例。
    同目录临时文件 fsync/关闭后 replace；不承诺跨进程 CAS 或断电耐久。
    """

    with _CONFIG_LOCK:
        path = config_file or (get_paths().config_dir / "zhuniao.toml")
        # 未初始化时也不因一次失败的写入提前发布内存。
        cfg = _CONFIG if _CONFIG is not None else (load_config() if values is None else None)
        payload = dict(values if values is not None else cfg.values)
        env_token = payload.get("_web_token_env") or (cfg is not None and cfg.get("_web_token_env"))
        sidecar_token = payload.get("_web_token_sidecar") or (cfg is not None and cfg.get("_web_token_sidecar"))
        payload = {k: v for k, v in payload.items()
                   if not k.startswith("_") and not (sidecar_token and k == "webapi_token")}
        if env_token:
            payload.pop("webapi_token", None)
            previous = _flatten(load_toml(path))
            if "webapi_token" in previous:
                payload["webapi_token"] = previous["webapi_token"]
        validate_config(payload)

        lines = [
            "# 竹鸟 2.0 配置（界面上改的会写到这里）",
            "# 键名 = 代码里的配置项；[分组] 写法会被展平成 分组_键，两种都认。",
            f"# 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]
        for key in sorted(payload):
            lines.append(f"{key} = {toml_value(payload[key])}")
        text = "\n".join(lines) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as fh:
                temporary = Path(fh.name)
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            # Windows 也必须先关闭临时文件，替换失败由调用者看到原异常。
            os.replace(temporary, path)
            temporary = None  # 提交后不再执行可能失败的文件操作。
        except BaseException as exc:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    exc.add_note(f"清理配置临时文件失败：{temporary}: {cleanup_error}")
            raise
        return path


def set_group_reception(group_id: str, enabled: bool) -> ZbConfig:
    """在同一配置锁内读改写；存盘失败不发布，也不覆盖其他群的修改。"""
    if type(group_id) is not str or not re.fullmatch(r"[1-9][0-9]*", group_id):
        raise ValueError("group_id 必须是 canonical 正数字字符串")
    if type(enabled) is not bool:
        raise ValueError("receive_enabled 必须是 bool")
    with _CONFIG_LOCK:
        current = _CONFIG if _CONFIG is not None else load_config()
        groups = list(current.get("qq_disabled_groups", []))
        if enabled:
            groups = [gid for gid in groups if gid != group_id]
        elif group_id not in groups:
            groups.append(group_id)
        return patch_config({"qq_disabled_groups": groups})


def set_group_participation(group_id: str, enabled: bool, probability: int | float) -> ZbConfig:
    """锁内复制并更新单群配置；校验/存盘成功才发布。"""
    item = {"id": group_id, "enabled": enabled, "probability": probability}
    validate_config({"qq_group_participation": [item]})
    with _CONFIG_LOCK:
        current = _CONFIG if _CONFIG is not None else load_config()
        groups = [dict(row) for row in current.get("qq_group_participation", [])]
        index = next((i for i, row in enumerate(groups) if row["id"] == group_id), len(groups))
        groups[index:index + 1] = [item]
        return patch_config({"qq_group_participation": groups})


def patch_config(changes: dict[str, Any], *, persist: bool = True) -> ZbConfig:
    """锁内合并最新快照；持久化成功才发布。persist=False 仅改内存。

    IO 期间 get/set/reload/其他保存会等待；调用者仍须遵守 values 不原地修改
    的不可变约定。此锁不协调其他进程，也不能消除 replace 后进程崩溃窗口。
    """

    global _CONFIG
    with _CONFIG_LOCK:
        unknown = [k for k in changes
                   if k not in DEFAULTS and k != REQUEST_OPTIONS_KEY and not k.startswith("_")]
        if unknown:
            raise KeyError(f"没有这些配置项：{', '.join(sorted(unknown))}")
        # 懒加载只作候选：写失败时连 None 单例也维持原状。
        current = _CONFIG if _CONFIG is not None else load_config()
        previous_text = current.get(REQUEST_OPTIONS_KEY, "")
        previous = parse_text(previous_text) if previous_text else {}
        # 换接口地址：旧 header 非空而这次又没显式给 include_headers 就拒绝，绝不静默带走或丢掉。
        # 这一条放在总入口，页面/接口改配置都绕不过去（比较口径与模型方案一致：rstrip("/")）。
        if "llm_base_url" in changes:
            given = set(parse_text(changes[REQUEST_OPTIONS_KEY])) if REQUEST_OPTIONS_KEY in changes else set()
            if header_change_blocked(current.get("llm_base_url", ""), changes["llm_base_url"],
                                     previous, given):
                raise ValueError(HEADER_CONFIRM_REQUIRED)
        if "_web_token_sidecar" in changes or (current.get("_web_token_sidecar") and "webapi_token" in changes):
            raise ValueError("加密管理令牌只能在本机管理，不允许通过配置补丁修改")
        patch = {k: v for k, v in changes.items() if k != "_root"}
        if REQUEST_OPTIONS_KEY in patch:
            # 子键级合并（总入口合同：没提交的子键一律继承旧值，只有显式 {} 才清空那一项）。
            # 只改 include_body 的调用方不能把已保存的 header 一并丢掉；空文本/{} 不含子键，
            # 因此什么都不改。合并结果写进局部副本，不改调用者传进来的 dict。
            patch[REQUEST_OPTIONS_KEY] = request_options_mod.dump(
                request_options_mod.resolve(parse_text(patch[REQUEST_OPTIONS_KEY]), previous))
        new = current.with_overrides(**patch)
        validate_config(new.values)
        from .context_budget import validate_budget_patch
        validate_budget_patch(current, new, patch)
        if persist:
            # 按有效值保存，避免被 with_overrides 忽略的 None 仅落入磁盘。
            changed = {k: v for k, v in new.values.items() if DEFAULTS.get(k) != v}
            save_config(changed)
        # replace 后只做赋值，不再调用可失败的 IO 或发布回调。
        _bump(current, new)
        _CONFIG = new
        return new

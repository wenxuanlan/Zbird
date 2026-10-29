"""模型方案历史：接口地址 / 模型 / 轻量模型 / 密钥 的整组快照与切换。

存储是 config_dir/model-profiles.dpapi：整份 JSON 用当前用户 DPAPI 加密
（复用 proxy_credentials._crypt/_safe_path，显式传本文件路径）。
活动配置仍是 config/zhuniao.toml 的路由与思考 llm_* 键；本模块只维护历史并调用
patch_config 实际切换，不改变 llm.settings() 的环境变量优先级。

密钥只出现在历史密文里（活动配置的密钥仍在 config/zhuniao.toml 明文），
任何返回值都不含密钥或片段。存储损坏时拒绝覆盖、不静默回退；列表是纯读，
不会顺手落盘。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import config as config_mod
from . import reasoning, request_options
from .context_budget import current_capacity
from .paths import get_paths
from .proxy_credentials import CredentialError, _crypt, _safe_path

FILE_NAME = "model-profiles.dpapi"
HISTORY_NAME = "当前配置"
ENV_OVERRIDE_VARS = ("ZB_LLM_BASE_URL", "ZB_LLM_API_KEY", "ZB_LLM_MODEL")
MAX_STORE_BYTES = 4 * 1024 * 1024  # 只防损坏/异常大文件，不限制条目数
PROFILE_KEYS = frozenset({"id", "name", "base_url", "model", "cheap_model", "api_key"})
CONFIG_KEYS = ("llm_base_url", "llm_model", "llm_cheap_model", "llm_api_key",
               "llm_reasoning_mode", "llm_reasoning_effort", "llm_reasoning_budget",
               request_options.CONFIG_KEY)

# 串行读改存 + 切换；再套 config._CONFIG_LOCK，避免别的设置 PUT 插进
# 「读当前配置 → 存历史 → patch」之间。两把锁都是 RLock，patch 可重入。
_LOCK = threading.RLock()
_MISSING = object()


class ModelProfileError(ValueError):
    """受控错误：消息固定、可展示，不含用户密钥或底层异常正文。"""


class ModelProfileCorrupt(ModelProfileError):
    def __init__(self) -> None:
        super().__init__("模型方案存储不可读取或已损坏；未改动原文件")


class ModelProfileNotFound(ModelProfileError):
    def __init__(self) -> None:
        super().__init__("没有这个模型方案")


class ModelProfileStorage(ModelProfileError):
    def __init__(self) -> None:
        super().__init__("模型方案保存失败；历史未确认写入，原配置保持不变")


class ModelProfileApply(ModelProfileError):
    def __init__(self) -> None:
        super().__init__("方案历史已保存，但当前配置未切换；原配置保持不变")


class ModelProfileSwitch(ModelProfileError):
    def __init__(self) -> None:
        super().__init__("模型方案切换失败；原配置保持不变")


# --------------------------------------------------------------------- 校验


def _text(value: object, limit: int, *, required: bool, label: str) -> str:
    if not isinstance(value, str):
        raise ModelProfileError(f"{label}必须是文本")
    if required and not value.strip():
        raise ModelProfileError(f"{label}不能为空")
    if len(value) > limit:
        raise ModelProfileError(f"{label}不能超过 {limit} 字符")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ModelProfileError(f"{label}不能包含控制字符")
    return value


def _url(value: object, *, required: bool) -> str:
    text = _text(value, 2048, required=required, label="接口地址")
    if not text:
        return ""
    if any(c.isspace() for c in text):
        raise ModelProfileError("接口地址不能包含空白字符")
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ModelProfileError("接口地址不是合法的 http(s) URL") from None
    if (parts.scheme not in ("http", "https") or not parts.netloc or not host
            or parts.netloc.endswith(":") or (port is not None and port <= 0)
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment):
        raise ModelProfileError("接口地址必须是 http(s) URL，且主机和端口有效、不带账号、查询参数或片段")
    return text


def _key(value: object) -> str:
    return _text(value, 8192, required=False, label="密钥")


# --------------------------------------------------------------------- 存储


def _path() -> Path:
    return get_paths().config_dir / FILE_NAME


def _save_store(items: list[dict[str, Any]]) -> None:
    """原子写密文；任何失败都只报固定文案，不把底层异常带出去。"""
    temporary: Path | None = None
    try:
        # 先校验再加密，避免写出一份自己都读不回来的历史。
        _validate_items(items)
        payload = json.dumps({"version": 1, "profiles": items}, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        encrypted = _crypt(payload)
        if len(encrypted) > MAX_STORE_BYTES:
            raise ModelProfileStorage()
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _safe_path(path)
        fd, name = tempfile.mkstemp(prefix=".model-profiles-", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None  # 提交后不再做可能失败的文件操作
    except ModelProfileError:
        raise
    except Exception:
        raise ModelProfileStorage() from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _load_store() -> list[dict[str, Any]]:
    """纯读；缺文件 = 空；任何损坏都抛固定错误，不回退也不改写。"""
    try:
        path = _path()
        _safe_path(path)
        if not path.exists():
            return []
        if path.stat().st_size > MAX_STORE_BYTES:
            raise ModelProfileCorrupt()
        raw = _crypt(path.read_bytes(), True)
        data = json.loads(raw.decode("utf-8"))
    except ModelProfileCorrupt:
        raise
    except FileNotFoundError:
        return []
    except (CredentialError, OSError, UnicodeError, ValueError):
        raise ModelProfileCorrupt() from None
    if (not isinstance(data, dict) or set(data) != {"version", "profiles"}
            or data.get("version") != 1 or not isinstance(data.get("profiles"), list)):
        raise ModelProfileCorrupt()
    try:
        _validate_items(data["profiles"])
    except ModelProfileError:
        raise ModelProfileCorrupt() from None
    return data["profiles"]


def _validate_items(items: list[Any]) -> None:
    """读回校验：不相信解密后的 JSON，字段类型、长度、控制符、URL 全查。"""
    if not isinstance(items, list):
        raise ModelProfileError("模型方案列表无效")
    ids: list[int] = []
    for entry in items:
        _validate_stored(entry)
        ids.append(entry["id"])
    if len(set(ids)) != len(ids):
        raise ModelProfileError("模型方案 id 重复")


def _validate_stored(entry: Any) -> None:
    allowed = PROFILE_KEYS | {"reasoning", "request_options"}
    if not isinstance(entry, dict) or not PROFILE_KEYS.issubset(entry) or set(entry) - allowed:
        raise ModelProfileError("模型方案条目结构无效")
    if type(entry["id"]) is not int or entry["id"] <= 0:
        raise ModelProfileError("模型方案 id 无效")
    _text(entry["name"], 80, required=True, label="名称")
    _url(entry["base_url"], required=False)
    _text(entry["model"], 200, required=False, label="模型")
    _text(entry["cheap_model"], 200, required=False, label="轻量模型")
    _key(entry["api_key"])
    _reasoning(entry.get("reasoning", {}))
    _options(entry.get("request_options", {}))


def _reasoning(value: Any) -> dict[str, Any]:
    try:
        return reasoning.normalize(value)
    except ValueError:
        raise ModelProfileError("思考设置无效") from None


def _options(value: Any) -> dict[str, Any]:
    """高级请求选项严格校验；旧条目没有这个键时等同空配置。"""
    try:
        return request_options.full(value)
    except ValueError:
        raise ModelProfileError("高级请求设置无效") from None


def _options_from_config(cfg: Any) -> dict[str, Any]:
    try:
        return request_options.normalize_text(cfg.get(request_options.CONFIG_KEY, ""))
    except ValueError:
        raise ModelProfileError("高级请求设置无效") from None


def _identity(profile: dict[str, Any]) -> tuple:
    return (profile["base_url"], profile["model"], profile["cheap_model"], profile["api_key"],
            _reasoning(profile.get("reasoning", {})),
            request_options.dump(_options(profile.get("request_options", {}))))


def _next_id(items: list[dict[str, Any]]) -> int:
    return max((item["id"] for item in items), default=0) + 1


# --------------------------------------------------------------------- 公开视图


def _values_from_config(cfg: Any) -> dict[str, Any]:
    """快照当前路由、思考设置与高级请求选项；非法时明确拒绝，绝不写出坏历史。"""
    try:
        values = {
            "base_url": _url(str(cfg.get("llm_base_url") or ""), required=False),
            "model": _text(str(cfg.get("llm_model") or ""), 200, required=False, label="模型"),
            "cheap_model": _text(str(cfg.get("llm_cheap_model") or ""), 200, required=False, label="轻量模型"),
            "api_key": _key(str(cfg.get("llm_api_key") or "")),
            "reasoning": reasoning.from_config(cfg),
            "request_options": request_options.normalize_text(cfg.get(request_options.CONFIG_KEY, "")),
        }
    except ValueError:
        raise ModelProfileError("当前配置不能保存为模型方案（接口地址、字段、思考或高级请求设置无效）；未切换") from None
    return values


def _public(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": profile["id"],
        "name": profile["name"],
        "base_url": profile["base_url"],
        "model": profile["model"],
        "cheap_model": profile["cheap_model"],
        "key_saved": bool(profile["api_key"]),
        "reasoning": _reasoning(profile.get("reasoning", {})),
        "request_options": request_options.public(_options(profile.get("request_options", {}))),
    }


def current() -> dict[str, Any]:
    cfg = config_mod.get_config()
    return {
        "base_url": str(cfg.get("llm_base_url") or ""),
        "model": str(cfg.get("llm_model") or ""),
        "cheap_model": str(cfg.get("llm_cheap_model") or ""),
        "key_saved": bool(str(cfg.get("llm_api_key") or "")),
        "reasoning": reasoning.from_config(cfg),
        "request_options": request_options.public(_options_from_config(cfg)),
    }


def environment_override() -> bool:
    """只提示，不改环境：llm.settings() 优先读这三个非空变量。"""
    return any(os.environ.get(name) for name in ENV_OVERRIDE_VARS)


def _view(items: list[dict[str, Any]]) -> dict[str, Any]:
    capacity = current_capacity()  # 纯读：只读当前路由与缓存，不外呼；不返回密钥或地址。
    return {
        "profiles": [_public(item) for item in items],
        "current": current(),
        "capacity": {name: capacity.get(name) for name in
                     ("model", "source", "window", "manual_window")},
        "environment_override": environment_override(),
        "saved": _path().exists(),
    }


def listing() -> dict[str, Any]:
    with _LOCK, config_mod._CONFIG_LOCK:
        return _view(_load_store())


# --------------------------------------------------------------------- 保存 / 切换


def _parse(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ModelProfileError("请求必须是对象")
    pid = body.get("id")
    if pid is not None and (type(pid) is not int or pid <= 0):
        raise ModelProfileError("方案 id 无效")
    name = _text(body.get("name"), 80, required=True, label="名称")
    base_url = _url(body.get("base_url"), required=True)
    model = _text(body.get("model"), 200, required=True, label="模型")
    cheap_model = _text(body.get("cheap_model", ""), 200, required=False, label="轻量模型")
    api_key = body.get("api_key", _MISSING)
    if api_key is not _MISSING:
        api_key = _key(api_key)
    options: Any = _MISSING
    if "request_options" in body:
        try:
            # 本模块的拒绝文案是固定模板（只点名规则，不复述用户输入），可以直接展示。
            options = request_options.normalize(body["request_options"])
        except ValueError as exc:
            raise ModelProfileError(str(exc)) from None
    return {"id": pid, "name": name, "base_url": base_url, "model": model,
            "cheap_model": cheap_model, "api_key": api_key,
            "reasoning": _reasoning(body.get("reasoning", {})),
            # 只保留真正提交的子键：没提交＝沿用旧值，显式 {}＝清空，避免用补出来的空对象
            # 冒充"我已确认这条上游的 header"。
            "request_options": options}


def _apply(values: dict[str, Any], error: type[ModelProfileError]) -> None:
    option = _reasoning(values.get("reasoning", {}))
    changes = {"llm_base_url": values["base_url"], "llm_model": values["model"],
               "llm_cheap_model": values["cheap_model"], "llm_api_key": values["api_key"],
               "llm_reasoning_mode": option["mode"], "llm_reasoning_effort": option["effort"],
               "llm_reasoning_budget": option.get("budget", -1),
               # 总是写全三项（含显式 include_headers）：配置总入口据此判断"这条线路的
               # 地址变更已经带上了对 header 的处置"，不会把切换误判成偷偷继承。
               request_options.CONFIG_KEY: request_options.dump(_options(values.get("request_options", {})))}
    try:
        config_mod.patch_config(changes)
    except Exception:
        raise error() from None


def _save_history(items: list[dict[str, Any]], cfg: Any) -> None:
    current_values = _values_from_config(cfg)
    if any(_identity(item) == _identity(current_values) for item in items):
        return
    items.append({"id": _next_id(items), "name": HISTORY_NAME, **current_values})


def save_and_apply(body: Any) -> dict[str, Any]:
    fields = _parse(body)
    with _LOCK, config_mod._CONFIG_LOCK:
        cfg = config_mod.get_config()
        items = _load_store()
        _save_history(items, cfg)

        target = None
        if fields["id"] is not None:
            target = next((item for item in items if item["id"] == fields["id"]), None)
            if target is None:
                raise ModelProfileNotFound()
            if fields["api_key"] is _MISSING and (
                    target["base_url"].rstrip("/") != fields["base_url"].rstrip("/")):
                # 换 provider 时绝不把原密钥默默带过去；要么重填，要么显式空。
                raise ModelProfileError("更改接口地址时必须重新填写密钥；本地无密钥请显式传空字符串")
            values = {key: fields[key] for key in ("name", "base_url", "model", "cheap_model", "reasoning")}
            values["api_key"] = target["api_key"] if fields["api_key"] is _MISSING else fields["api_key"]
        else:
            values = {key: fields[key] for key in ("name", "base_url", "model", "cheap_model", "reasoning")}
            values["api_key"] = "" if fields["api_key"] is _MISSING else fields["api_key"]

        previous_options = _options(target.get("request_options", {})) if target else {}
        submitted_options = None if fields["request_options"] is _MISSING else fields["request_options"]
        given = set(submitted_options or {})
        if request_options.header_change_blocked(
                target["base_url"] if target else values["base_url"],
                values["base_url"], previous_options, given):
            # 旧 header 非空又换了地址，本次却没显式给 include_headers：拒绝，原方案与原配置都不动。
            raise ModelProfileError(request_options.HEADER_CONFIRM_REQUIRED)
        values["request_options"] = request_options.resolve(submitted_options, previous_options)

        if target is None:
            family = next((item for item in items if _identity(item) == _identity(values)), None)
            if family is not None:
                family["name"] = values["name"]
                profile_id = family["id"]
            else:
                profile_id = _next_id(items)
                items.append({"id": profile_id, **values})
        elif _identity(target) == _identity(values):
            target["name"] = values["name"]
            profile_id = target["id"]
        else:
            # 旧值保留为独立条目（其它条目已有同四字段就不重复写），再更新原 id。
            old = {**target, "id": _next_id(items)}
            if not any(item is not target and _identity(item) == _identity(old) for item in items):
                items.append(old)
            target.update(values)
            # 编辑回某个已存在的历史值时，多余副本与自身重复：保留原 id，去掉副本。
            twin = next((item for item in items if item is not target
                         and _identity(item) == _identity(target)), None)
            if twin is not None:
                items.remove(twin)
            profile_id = target["id"]

        _save_store(items)
        _apply(values, ModelProfileApply)
        return {"id": profile_id, **_view(items)}


def activate(profile_id: int) -> dict[str, Any]:
    if type(profile_id) is not int or profile_id <= 0:
        raise ModelProfileNotFound()
    with _LOCK, config_mod._CONFIG_LOCK:
        items = _load_store()
        target = next((item for item in items if item["id"] == profile_id), None)
        if target is None:
            raise ModelProfileNotFound()
        # 与保存一致：先备份当前未保存的活动配置（含密钥）再切换，失败也不丢。
        _save_history(items, config_mod.get_config())
        _save_store(items)
        _apply(target, ModelProfileSwitch)
        return {"id": profile_id, **_view(items)}

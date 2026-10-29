"""竹鸟2.0 插件系统：文件夹即插件（像 DSH）。

一个插件 = ``<根>/plugins/<id>/`` 文件夹：

    plugin.json   清单：{"id","名字","版本","说明","入口","开关"}
    main.py       def create(ctx) -> 对象（钩子方法按名字认，有哪个接哪个）
    ui/           可选：插件自带界面页（静态文件，挂在 /plugins/<id>/ui/ 下）

钩子点（第一版六处，宿主按名字反射调用，异常一律吞掉记日志——插件坏了不能拖死宿主）：

    on_incoming(msg) -> dict | None   收到消息后、回话参谋判定前；返回 None = 吞掉这条
    on_outgoing(where, text)          她每说完一段话之后（只看不改）
    on_tick(now_ms, heavy) -> bool    心跳每圈；返回 True = 这一圈我接管了
    on_command(text, msg) -> str|None 主人的 / 命令；返回字符串就当她的回复说出去
    get_tools() -> list[dict]         注册工具（名字/说明/参数/处理函数）
    get_pages() -> list[dict]         界面插件页（名字 + 相对路径）

清单示例（plugin.json）：

    {"id": "org.zhuniao.daily", "名字": "日常心跳", "版本": "1.0.0",
     "说明": "消化记忆、主动找话、收拾档案的日常循环", "开关": true}

设计纪律（1.0→2.0 的教训）：
- 宿主只认契约不认实现：装/停/卸载 = 改清单里的「开关」+ 重新加载，不改宿主代码。
- 插件工具统一走工具登记处（register_tool，source=插件 id），卸载时按 source 清场。
- 任何钩子抛异常都不许外泄：记日志、继续跑。
"""

from __future__ import annotations

import hashlib
from uuid import uuid4
from functools import wraps
from threading import Lock
import re
import importlib.util
import json
import logging
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from .paths import get_paths
from .textutil import now_ms
from .tools import REGISTRY_LOCK, ToolSpec, publish_tools, remove_owned, validate_spec

log = logging.getLogger("zhuniao.plugins")

# 钩子名 → 说明（宿主反射认领；插件对象上有哪个接哪个）
HOOKS: dict[str, str] = {
    "on_incoming": "收到消息后（可改可吞）",
    "on_outgoing": "她说完话之后",
    "on_reply_polish": "发送前润色对话正文（仅一个 ACTIVE 插件）",
    "on_tick": "心跳每圈（可接管）",
    "on_command": "主人的 / 命令",
    "get_tools": "注册工具",
    "get_pages": "界面插件页",
    "get_model_adapter": "模型线路适配（按 base_url/model 认领一次请求）",
}


# ---------------------------------------------------------------- 清单


@dataclass
class Manifest:
    """plugin.json 的影子。中文键是给人看的，代码字段用英文。"""

    id: str
    name: str = ""
    version: str = "0.0.0"
    description: str = ""
    entry: str = "main.py"
    enabled: bool = True
    raw: dict[str, Any] = field(default_factory=dict)
    dir: Path = field(default_factory=Path)

    @classmethod
    def load(cls, dir_: Path) -> "Manifest | None":
        mf = dir_ / "plugin.json"
        if not mf.is_file():
            return None
        try:
            raw = json.loads(mf.read_text(encoding="utf-8"))
        except Exception as exc:  # 坏清单不算插件，但不能让别的插件也装不上
            log.warning("清单读不了 %s：%s", mf, exc)
            return None
        pid = str(raw.get("id") or dir_.name).strip()
        return cls(
            id=pid,
            name=str(raw.get("名字") or raw.get("name") or pid),
            version=str(raw.get("版本") or raw.get("version") or "0.0.0"),
            description=str(raw.get("说明") or raw.get("description") or ""),
            entry=str(raw.get("入口") or raw.get("entry") or "main.py"),
            enabled=bool(raw.get("开关", raw.get("enabled", True))),
            raw=raw,
            dir=dir_,
        )

    def save_enabled(self, enabled: bool) -> None:
        """把开关写回清单（装/停就是改这一个字，其余不动）。"""

        self.raw["开关"] = bool(enabled)
        self.enabled = enabled
        (self.dir / "plugin.json").write_text(
            json.dumps(self.raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


# ---------------------------------------------------------------- 插件上下文


class PluginContext:
    """发给插件的那只手：能拿配置、路径、库、说话、登记工具——到此为止。"""

    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        self.owner = object()
        self.state = "STAGING"
        self.poisoned = False
        self.stage: dict[str, ToolSpec] = {}
        self.handle: PluginHandle | None = None

    # -- 基础 --
    @property
    def config(self) -> Any:
        from .config import get_config

        return get_config()

    @property
    def paths(self) -> Any:
        return get_paths()

    @property
    def db(self) -> Any:
        from . import db

        return db

    @property
    def log(self) -> logging.Logger:
        return logging.getLogger(f"zhuniao.plugins.{self.plugin_id}")

    def now(self) -> str:
        from .textutil import now_text

        return now_text()

    # -- 能做事 --
    def say(self, where_key: str, text: str, *, split: bool = True) -> list[str]:
        """返回 list 兼容 SendResult；用 .receipt() 判状态，非空只代表已有确认段。"""

        from . import loop

        return loop.speak_sync(where_key, text, split=split)

    def register_tool(
        self,
        name: str,
        description: str,
        params: list[dict[str, Any]],
        handler: Callable[..., Any],
        *,
        scope: str = "插件",
        danger: bool = False,
    ) -> None:
        """Stage during create/get_tools; ACTIVE registration is generation-owned."""
        from .tools import Param

        try:
            if not isinstance(params, (list, tuple)) and params is not None:
                raise ValueError("工具参数必须为列表")
            ps = []
            for p in params or []:
                if not isinstance(p, dict):
                    raise ValueError("工具参数必须为对象")
                ps.append(Param(
                    name=str(p.get("name") or p.get("名字") or ""),
                    type=str(p.get("type") or "string"),
                    description=str(p.get("description") or p.get("说明") or ""),
                    required=bool(p.get("required") or p.get("必填", False)),
                    default=p.get("default"),
                ))
            spec = ToolSpec(name=name, description=description.strip(), handler=handler,
                            params=tuple(ps), scope=scope, danger=danger,
                            source=self.plugin_id, owner=self.owner)
            validate_spec(spec)
            with REGISTRY_LOCK:
                if self.state == "CLOSED":
                    raise RuntimeError("插件上下文已关闭")
                if self.state == "STAGING":
                    if name in self.stage:
                        raise RuntimeError(f"工具重名：{name}")
                    self.stage[name] = spec
                else:
                    publish_tools([spec])
                    if self.handle is not None:
                        self.handle.tools.append(name)
        except BaseException:
            with REGISTRY_LOCK:
                if self.state == "STAGING":
                    self.poisoned = True
            raise



# ---------------------------------------------------------------- 插件句柄


@dataclass
class PluginHandle:
    manifest: Manifest
    instance: Any = None
    hooks: dict[str, Callable[..., Any]] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)
    pages: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    context: PluginContext | None = field(default=None, repr=False)
    module_name: str = ""
    module: Any = field(default=None, repr=False)
    previous_module: Any = field(default=None, repr=False)

    @property
    def id(self) -> str:
        return self.manifest.id

    def log_line(self, text: str) -> None:
        """插件出错时宿主代记一笔（插件自己坏不该静默）。"""

        logging.getLogger(f"zhuniao.plugins.{self.id}").warning("%s", text)

    def collect(self) -> None:
        """按名字认领钩子。"""

        self.hooks = {h: getattr(self.instance, h) for h in HOOKS if callable(getattr(self.instance, h, None))}

    def row(self) -> dict[str, Any]:
        return {
            "id": self.manifest.id,
            "名字": self.manifest.name,
            "版本": self.manifest.version,
            "说明": self.manifest.description,
            "开着": self.manifest.enabled and not self.error,
            "钩子": sorted(self.hooks),
            "钩子数": len(self.hooks),
            "工具": list(self.tools),
            "页面": [dict(page) if self.manifest.enabled and not self.error
                     else {k: v for k, v in page.items() if k != "URL"} for page in self.pages],
            "目录": str(self.manifest.dir),
            "出错": self.error,
        }


# ---------------------------------------------------------------- 宿主


PLUGINS: dict[str, PluginHandle] = {}
_LIFECYCLE = Lock()


def _lifecycle(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        # 不等待执行插件代码的另一控制操作；也不把锁带进静态文件响应。
        if not _LIFECYCLE.acquire(blocking=False):
            raise RuntimeError("插件启停/重载进行中，请稍后重试")
        try:
            return fn(*args, **kwargs)
        finally:
            _LIFECYCLE.release()
    return guarded


@_lifecycle
def plugin_settings(pid: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Management-only optional contract; lifecycle lock prevents unload during a write."""
    if not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", pid):
        raise ValueError("插件设置参数无效")
    if payload is not None and not isinstance(payload, dict):
        raise ValueError("插件设置参数无效")
    with REGISTRY_LOCK:
        handle = PLUGINS.get(pid)
        if (handle is None or not handle.manifest.enabled or handle.error
                or handle.context is None or handle.context.state != "ACTIVE"):
            raise RuntimeError("插件未启用或不可用，请先启用插件")
        getter = getattr(handle.instance, "get_settings", None)
        saver = getattr(handle.instance, "save_settings", None)
    if not callable(getter) or not callable(saver):
        raise RuntimeError("插件不支持设置")
    try:
        result = getter() if payload is None else saver(payload)
        if not isinstance(result, dict):
            raise ValueError("invalid contract")
        return result
    except Exception:
        raise ValueError("插件设置读取或保存失败，请检查设置") from None


def page_directory(man: Manifest, value: str) -> Path:
    """页面路径只认插件内非空子目录；不是 URL，也不接受文件入口。"""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", man.id):
        raise ValueError("插件 id 不是安全路径段")
    path = value.replace("\\", "/")
    if (not path.strip() or PureWindowsPath(path).drive or path.startswith("/")
            or any(p in ("", ".", "..") for p in path.split("/"))
            or any(c in path for c in ':\x00')):
        raise ValueError("页面路径必须是非空相对子目录")
    root = man.dir.resolve(strict=True)
    directory = (root / path).resolve(strict=True)
    if directory == root or not directory.is_relative_to(root) or not directory.is_dir():
        raise ValueError("页面目录越界或不存在")
    index = (directory / "index.html").resolve(strict=True)
    if not index.is_relative_to(directory) or not index.is_file():
        raise ValueError("页面缺少目录内 index.html")
    return directory


def _collect_pages(handle: PluginHandle, getter: Callable[..., Any]) -> None:
    """单页声明错误不影响其它页面/运行钩子；无效项只有错误，没有 URL。"""
    seen: set[str] = set()
    try:
        for raw in getter() or []:
            page: dict[str, Any] = {"名字": "", "路径": ""}
            try:
                if not isinstance(raw, dict):
                    raise ValueError("页面声明必须是对象")
                page.update(名字=str(raw.get("名字") or raw.get("name") or "").strip(),
                            路径=str(raw.get("路径") or raw.get("path") or ""))
                if not page["名字"]:
                    raise ValueError("页面名字为空")
                page_directory(handle.manifest, page["路径"])
                canonical = page["路径"].replace("\\", "/")
                page_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                if page_id in seen:
                    raise ValueError("重复页面目录")
                seen.add(page_id)
                page.update(id=page_id, URL=f"/plugins/{handle.id}/ui/{page_id}/index.html")
            except Exception as exc:
                page["出错"] = str(exc)
            handle.pages.append(page)
    except Exception as exc:
        handle.pages.append({"名字": "页面声明", "路径": "", "出错": str(exc)})


def page_target(pid: str, page_id: str) -> Path | None:
    """每次请求重新验证当前句柄和目录，停用/失败重载没有旧挂载残留。"""
    with REGISTRY_LOCK:
        handle = PLUGINS.get(pid)
    if handle is None or not handle.manifest.enabled or handle.error:
        return None
    for page in handle.pages:
        if page.get("id") == page_id and page.get("URL"):
            try:
                directory = page_directory(handle.manifest, page["路径"])
                with REGISTRY_LOCK:
                    return directory if PLUGINS.get(pid) is handle and handle.manifest.enabled else None
            except Exception:
                return None
    return None


def _module_name(pid: str) -> str:
    # Full id digest prevents punctuation collisions; each generation is distinct.
    return f"zbplugin_{hashlib.sha256(pid.encode()).hexdigest()}_{uuid4().hex}"


def _clean_module(handle: PluginHandle) -> None:
    if handle.module is not None and sys.modules.get(handle.module_name) is handle.module:
        if handle.previous_module is None:
            del sys.modules[handle.module_name]
        else:
            sys.modules[handle.module_name] = handle.previous_module


def _publish(handle: PluginHandle) -> None:
    with REGISTRY_LOCK:
        if handle.id in PLUGINS:
            raise RuntimeError(f"插件 id 重复：{handle.id}")
        ctx = handle.context
        if ctx is not None:
            if ctx.poisoned or ctx.state != "STAGING":
                raise RuntimeError("插件注册事务已失败或关闭")
            try:
                publish_tools(list(ctx.stage.values()))
                handle.tools = list(ctx.stage)
                PLUGINS[handle.id] = handle
                ctx.handle = handle
                ctx.state = "ACTIVE"
                ctx.stage.clear()
            except BaseException:
                remove_owned(handle.id, ctx.owner)
                if PLUGINS.get(handle.id) is handle:
                    del PLUGINS[handle.id]
                raise
        else:
            PLUGINS[handle.id] = handle


def _load_one(man: Manifest) -> PluginHandle:
    """One context, complete validation, then one tools/handle publication."""
    handle = PluginHandle(manifest=man)
    success = False
    try:
        if not man.enabled:
            _publish(handle)
            success = True
            return handle
        ctx = PluginContext(man.id)
        handle.context = ctx
        entry = man.dir / man.entry
        if not entry.is_file():
            raise ValueError(f"入口文件不存在：{man.entry}")
        mod_name = handle.module_name = _module_name(man.id)
        spec = importlib.util.spec_from_file_location(mod_name, entry)
        if spec is None or spec.loader is None:
            raise ValueError("importlib 拿不到 loader")
        module = handle.module = importlib.util.module_from_spec(spec)
        handle.previous_module = sys.modules.get(mod_name)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        create = getattr(module, "create", None)
        if not callable(create):
            raise ValueError("入口没有 create(ctx) 函数")
        handle.instance = create(ctx)
        handle.collect()
        getter = handle.hooks.pop("get_tools", None)
        if getter is not None:
            for declaration in getter() or []:
                if not isinstance(declaration, dict):
                    raise ValueError("工具声明必须是对象")
                ctx.register_tool(
                    str(declaration.get("名字") or declaration.get("name") or "").strip(),
                    str(declaration.get("说明") or declaration.get("description") or ""),
                    declaration.get("参数", declaration.get("params", [])),
                    declaration.get("处理") or declaration.get("handler"),
                    scope=str(declaration.get("分栏") or declaration.get("scope") or "插件"),
                    danger=bool(declaration.get("危险") or declaration.get("danger", False)),
                )
        pages_getter = handle.hooks.pop("get_pages", None)
        if pages_getter is not None:
            _collect_pages(handle, pages_getter)
        _publish(handle)
        success = True
        log.info("插件 %s v%s 装好了", man.id, man.version)
    except Exception:
        handle.error = traceback.format_exc(limit=3)
        log.error("插件 %s 装载失败：\n%s", man.id, handle.error)
    finally:
        if not success:
            with REGISTRY_LOCK:
                if handle.context is not None:
                    handle.context.state = "CLOSED"
                    handle.context.stage.clear()
                    remove_owned(man.id, handle.context.owner)
                if PLUGINS.get(man.id) is handle:
                    del PLUGINS[man.id]
                handle.instance = None
                handle.hooks.clear()
                handle.tools.clear()
                handle.pages.clear()
                # Keep a diagnostic row, never overwrite a different generation.
                if handle.error and man.id not in PLUGINS:
                    PLUGINS[man.id] = handle
            _clean_module(handle)
    return handle


@_lifecycle
def load_all() -> list[str]:
    """Unload previous generations before scanning; per-plugin atomic publication."""
    for handle in plugin_snapshot():
        _unload_locked(handle.id)
    root = get_paths().plugins_dir
    root.mkdir(parents=True, exist_ok=True)
    manifests = [man for directory in sorted(p for p in root.iterdir() if p.is_dir())
                 if (man := Manifest.load(directory)) is not None]
    counts: dict[str, int] = {}
    for man in manifests:
        counts[man.id] = counts.get(man.id, 0) + 1
    loaded = []
    for man in manifests:
        if counts[man.id] > 1:
            with REGISTRY_LOCK:
                PLUGINS[man.id] = PluginHandle(manifest=man, error="插件 id 重复")
            continue
        handle = _load_one(man)
        if handle.context is not None and handle.context.state == "ACTIVE":
            loaded.append(man.id)
    return loaded


def _unload_locked(pid: str) -> None:
    with REGISTRY_LOCK:
        handle = PLUGINS.pop(pid, None)
        if handle is None:
            return
        if handle.context is not None:
            handle.context.state = "CLOSED"
            handle.context.stage.clear()
            remove_owned(pid, handle.context.owner)
    _clean_module(handle)
    log.info("插件 %s 卸了", pid)


@_lifecycle
def unload(pid: str) -> None:
    _unload_locked(pid)


@_lifecycle
def reload(pid: str) -> str:
    with REGISTRY_LOCK:
        handle = PLUGINS.get(pid)
    if handle is None:
        return f"没有装着的插件：{pid}"
    man = handle.manifest
    _unload_locked(pid)
    fresh = Manifest.load(man.dir)
    if fresh is None:
        return f"清单读不了：{man.dir}"
    if fresh.id != pid:
        return f"插件 id 已改变，拒绝重载：{pid} -> {fresh.id}"
    handle = _load_one(fresh)
    return f"{pid} 重载完成（{'出错：' + handle.error if handle.error else '钩子 ' + '、'.join(handle.hooks)}）"


def _find_manifest(pid: str) -> Manifest | None:
    """找插件清单：先看装着的，停用了的就去磁盘上重新认。"""

    with REGISTRY_LOCK:
        handle = PLUGINS.get(pid)
    if handle is not None:
        return handle.manifest
    root = get_paths().plugins_dir
    if root.is_dir():
        for dir_ in sorted(p for p in root.iterdir() if p.is_dir()):
            man = Manifest.load(dir_)
            if man is not None and man.id == pid:
                return man
    return None


@_lifecycle
def set_enabled(pid: str, enabled: bool) -> str:
    """装上/停用：改清单开关 + 立即生效；停用保留无实例列表项供再次启用。"""

    man = _find_manifest(pid)
    if man is None:
        return f"没有这个插件：{pid}"
    with REGISTRY_LOCK:
        old_tools = list(PLUGINS[pid].tools) if pid in PLUGINS else []
    man.save_enabled(enabled)
    _unload_locked(pid)
    if not enabled:
        with REGISTRY_LOCK:
            PLUGINS[pid] = PluginHandle(manifest=man)
        return f"{pid} 已停用（工具 {'、'.join(old_tools) or '无'} 一并清场）"
    handle = _load_one(man)
    if handle.error:
        return f"{pid} 装上了但出错：{handle.error}"
    return f"{pid} 重载完成（{'钩子 ' + '、'.join(handle.hooks) if handle.hooks else '无运行钩子'}）"


# ---------------------------------------------------------------- 钩子派发（全部吞异常）


def run_on_incoming(msg: dict[str, Any]) -> dict[str, Any] | None:
    """按 id 顺序过一遍 on_incoming；谁返回 None 就整条吞掉。"""

    for handle in plugin_snapshot(active_only=True):
        hook = handle.hooks.get("on_incoming")
        if hook is None:
            continue
        try:
            msg = hook(dict(msg))
            if msg is None:
                return None
        except Exception as exc:
            handle.log_line(f"on_incoming 出错：{exc!r}")
    return msg


def run_reply_polish(where_key: str, text: str) -> str:
    """One generation, outside the registry lock; never expose plugin error text."""
    from . import execution
    from .outbound_gate import GateClosed, current_operation
    from .textutil import public_reply

    def check():
        token = current_operation()
        if token is not None:
            token.gate.check(token)
        context = execution.current()
        if context is not None:
            context.budget.check()

    def candidates():
        return [h for h in PLUGINS.values() if h.manifest.enabled and not h.error
                and h.context is not None and h.context.state == "ACTIVE"
                and "on_reply_polish" in h.hooks]

    if not text:
        return text
    check()
    with REGISTRY_LOCK:
        handles = candidates()
        if len(handles) != 1:
            return text
        handle = handles[0]
        hook = handle.hooks["on_reply_polish"]
    try:
        result = hook(where_key, text)
    except (execution.BudgetExceeded, GateClosed):
        raise
    except Exception as exc:
        handle.log_line(f"on_reply_polish 出错：{type(exc).__name__}")
        check()
        return text
    check()
    with REGISTRY_LOCK:
        current = candidates()
        if len(current) != 1 or current[0] is not handle:
            return text
    if (not isinstance(result, str) or not result.strip()
            or public_reply(result) != result):
        return text
    return result.strip()


def run_on_outgoing(where_key: str, text: str) -> None:
    for handle in plugin_snapshot(active_only=True):
        hook = handle.hooks.get("on_outgoing")
        if hook is None:
            continue
        try:
            hook(where_key, text)
        except Exception as exc:
            handle.log_line(f"on_outgoing 出错：{exc!r}")


def run_on_tick(now_ms: int, *, heavy: bool = False) -> bool:
    """心跳派发。任何一个插件接管（返回 True）就不走内置兜底。"""

    handled = False
    for handle in plugin_snapshot(active_only=True):
        hook = handle.hooks.get("on_tick")
        if hook is None:
            continue
        try:
            if hook(now_ms, heavy=heavy):
                handled = True
        except Exception as exc:
            handle.log_line(f"on_tick 出错：{exc!r}")
    return handled


def run_on_command(text: str, msg: dict[str, Any]) -> str | None:
    """主人的 / 命令：第一个给出回复的插件赢。"""

    for handle in plugin_snapshot(active_only=True):
        hook = handle.hooks.get("on_command")
        if hook is None:
            continue
        try:
            reply = hook(text, dict(msg))
            if reply:
                return str(reply)
        except Exception as exc:
            handle.log_line(f"on_command 出错：{exc!r}")
    return None


class ModelAdapterError(ValueError):
    """模型适配器选择失败；文案固定，不带上游/插件自由文本（llm 转成 prepare 错误）。"""


def model_adapter(base_url: str, model: str) -> Any | None:
    """按 base_url/model 选一个已启用、无错误且 ACTIVE 的插件适配器。

    没有插件认领就返回 None（宿主保持原 OpenAI 行为）。插件会同时认领时固定
    拒绝，不猜也不偷偷挑一个；getter/matches 出错同样固定报错，不静默退回默认，
    否则调用方会以为「没插件」而把请求发成 OpenAI 形状。
    锁外执行插件代码（getter/matches），收集后再在锁内核验句柄仍是 PLUGINS 里的
    当前对象且仍启用/ACTIVE/无错误：期间被关停/重载的不算，选择在返回时固化，
    一次 llm.chat 只选一次并整次复用。
    """

    base = str(base_url or "").strip()
    target = str(model or "").strip()
    if not base or not target:
        return None
    claimed: list[tuple[PluginHandle, Any]] = []
    for handle in plugin_snapshot(active_only=True):
        getter = handle.hooks.get("get_model_adapter")
        if getter is None:
            continue
        try:
            adapter = getter()
        except Exception as exc:
            raise ModelAdapterError("模型适配器加载失败") from exc
        if adapter is None:
            continue
        if not all(callable(getattr(adapter, hook, None)) for hook in ("matches", "prepare", "convert")):
            raise ModelAdapterError("模型适配器钩子不合契约")
        try:
            claimed_by = adapter.matches(base_url=base, model=target)
        except Exception as exc:
            raise ModelAdapterError("模型适配器匹配失败") from exc
        if claimed_by:
            claimed.append((handle, adapter))
    with REGISTRY_LOCK:
        claimed = [(handle, adapter) for handle, adapter in claimed
                   if PLUGINS.get(handle.id) is handle and handle.manifest.enabled
                   and not handle.error and handle.context is not None
                   and handle.context.state == "ACTIVE"]
    if not claimed:
        return None
    if len(claimed) > 1:
        raise ModelAdapterError("多个已启用插件都认领同一请求，已拒绝自动选择")
    return claimed[0][1]


def loaded_ids() -> list[str]:
    return [h.id for h in plugin_snapshot(active_only=True)]


def rows() -> list[dict[str, Any]]:
    with REGISTRY_LOCK:
        return [h.row() for h in PLUGINS.values()]


def plugin_snapshot(*, active_only: bool = False) -> tuple[PluginHandle, ...]:
    with REGISTRY_LOCK:
        return tuple(h for h in PLUGINS.values() if not active_only or
                     (h.context is not None and h.context.state == "ACTIVE" and not h.error))

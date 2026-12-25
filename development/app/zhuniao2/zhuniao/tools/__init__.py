"""竹鸟2.0 工具登记处。

一个工具只能登记一次，别处想用就查这里——1.0 的毛病是「通用工具 39 个 + QQ 专线 17 个」
两张表各管一半，同一个动作两边各写一遍参数说明，改一处忘一处。
2.0 只留一张表：谁提供、参数长什么样、要不要主人点头，都写在同一处。

用法：
    from zhuniao.tools import call_tool, openai_tool_specs
    res = call_tool("web_search", {"q": "..."})     # -> {"ok":bool,"text":str,"payload":Any}
"""

from __future__ import annotations

import inspect
import json
import re
import time
import uuid
from collections.abc import MutableMapping
from threading import RLock
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from ..textutil import now_ms, truncate, tool_record
from .. import execution
from ..outbound_gate import GateClosed

# 参数类型 → JSON Schema 类型
TYPES = {"string": "string", "int": "integer", "integer": "integer", "float": "number",
         "number": "number", "bool": "boolean", "boolean": "boolean", "array": "array",
         "object": "object"}


@dataclass(frozen=True)
class Param:
    name: str
    type: str = "string"
    description: str = ""
    required: bool = False
    default: Any = None
    enum: tuple[str, ...] = ()
    allow_empty: bool = False  # 必须显式给出，但 "" 表示清空；缺字段和 null 仍拒绝。

    def schema(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": TYPES.get(self.type.lower(), "string"),
            "description": self.description,
        }
        if out["type"] == "array":
            # ponytail: 当前数组均文本/字符串 QQ 号；未来混合或对象数组需显式元素 schema。
            out["items"] = {"type": "string"}
        if self.enum:
            out["enum"] = list(self.enum)
        return out


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    handler: Callable[..., Any]
    params: tuple[Param, ...] = ()
    scope: str = "通用"
    danger: bool = False  # 风险元数据（删除/费用/平台动作），不决定身份权限。
    tags: tuple[str, ...] = field(default_factory=tuple)
    source: str = "内置"  # 谁提供的（内置 / 插件 id）——插件卸载时按这个清场

    owner: object | None = field(default=None, repr=False, compare=False)

    def schema(self) -> dict[str, Any]:
        props = {p.name: p.schema() for p in self.params}
        required = [p.name for p in self.params if p.required]
        fn: dict[str, Any] = {"name": self.name, "description": self.description}
        fn["parameters"] = {"type": "object", "properties": props}
        if required:
            fn["parameters"]["required"] = required
        return {"type": "function", "function": fn}


# Shared publication boundary for tools and plugin handles; never held across user code.
REGISTRY_LOCK = RLock()


class ToolRegistry(MutableMapping[str, ToolSpec]):
    """Stable public mapping identity; iteration/views are detached snapshots.

    Standard mapping operations remain supported, not isinstance(dict), live views,
    mutable ToolSpec fields or unsynchronised access to private implementation data.
    """
    def __init__(self) -> None:
        self._data: dict[str, ToolSpec] = {}

    def __getitem__(self, key):
        with REGISTRY_LOCK:
            return self._data[key]

    def __setitem__(self, key, value):
        if not isinstance(value, ToolSpec) or key != value.name:
            raise ValueError("registry requires matching ToolSpec")
        validate_spec(value)
        with REGISTRY_LOCK:
            self._data[key] = value

    def __delitem__(self, key):
        with REGISTRY_LOCK:
            del self._data[key]

    def __iter__(self):
        return iter(self.copy())

    def __len__(self):
        with REGISTRY_LOCK:
            return len(self._data)

    def copy(self):
        with REGISTRY_LOCK:
            return self._data.copy()

    def get(self, key, default=None):
        with REGISTRY_LOCK:
            return self._data.get(key, default)

    def items(self):
        return self.copy().items()

    def keys(self):
        return self.copy().keys()

    def values(self):
        return self.copy().values()

    def pop(self, key, *default):
        with REGISTRY_LOCK:
            return self._data.pop(key, *default)

    def popitem(self):
        with REGISTRY_LOCK:
            return self._data.popitem()

    def clear(self):
        with REGISTRY_LOCK:
            self._data.clear()

    def setdefault(self, key, default=None):
        with REGISTRY_LOCK:
            if key not in self._data:
                self[key] = default
            return self._data[key]

    def update(self, *args, **kwargs):
        pending = dict(*args, **kwargs)
        for key, value in pending.items():
            if not isinstance(value, ToolSpec) or key != value.name:
                raise ValueError("registry requires matching ToolSpec")
            validate_spec(value)
        with REGISTRY_LOCK:
            self._data.update(pending)


TOOLS = ToolRegistry()

_OLD_PROFILE_TOOLS = frozenset({'note_person', 'read_impressions', 'forget_promise', 'impression_study_add'})


def active_tools(snapshot):
    """停用旧账工具时也过滤已有上下文，不修改注册表或授权对象。"""
    if not _OLD_PROFILE_TOOLS.intersection(snapshot):
        return snapshot
    from .. import db, people
    try:
        # 静态工具文档也可在还没有建库时生成。
        if not db.db_path().is_file() or not people.legacy_retired():
            return snapshot
    except ValueError:
        # 库未就绪时不能推断仍可使用旧写入。
        pass
    return {name: spec for name, spec in snapshot.items() if name not in _OLD_PROFILE_TOOLS}


def tool_snapshot() -> dict[str, ToolSpec]:
    return active_tools(TOOLS.copy())


def model_view(grants):
    """Compact presentation only; never use as the dispatch authorization."""
    return qq_actions.project(grants)


def validate_spec(spec: ToolSpec) -> None:
    if not isinstance(spec.name, str) or not spec.name.strip():
        raise ValueError("工具名字为空")
    if not callable(spec.handler):
        raise ValueError("工具处理函数不可调用")
    seen = set()
    for param in spec.params:
        if not isinstance(param, Param) or not param.name.strip() or param.name in seen:
            raise ValueError("工具参数无效或重名")
        seen.add(param.name)


def publish_tools(specs: Sequence[ToolSpec]) -> None:
    """Validate complete batch then publish under the shared state lock."""
    pending = {}
    for spec in specs:
        validate_spec(spec)
        if spec.name in pending:
            raise RuntimeError(f"工具重名：{spec.name}")
        pending[spec.name] = spec
    with REGISTRY_LOCK:
        for name in pending:
            if name in TOOLS:
                raise RuntimeError(f"工具重名：{name}（已由 {TOOLS[name].source} 提供）")
        TOOLS.update(pending)


def remove_owned(source: str, owner: object) -> None:
    with REGISTRY_LOCK:
        for name, expected in TOOLS.items():
            if (expected.source == source and expected.owner is owner
                    and TOOLS.get(name) is expected):
                del TOOLS[name]



def register_tool(
    name: str,
    description: str,
    handler: Callable[..., Any],
    params: Sequence[Param] = (),
    *,
    scope: str = "通用",
    danger: bool = False,
    tags: Sequence[str] = (),
    replace: bool = False,
    source: str = "内置",
) -> None:
    """函数式登记（插件加载器用这口）。重名默认拒绝——重名是「两张表」的来源。"""

    spec = ToolSpec(
        name=name,
        description=description.strip(),
        handler=handler,
        params=tuple(params),
        scope=scope,
        danger=danger,
        tags=tuple(tags),
        source=source,
    )
    validate_spec(spec)
    with REGISTRY_LOCK:
        if name in TOOLS and not replace:
            raise RuntimeError(f"工具重名：{name}（已由 {TOOLS[name].source} 提供）")
        TOOLS[name] = spec


def unregister(name: str) -> bool:
    """注销一个工具（插件卸载时清场）。返回是否真删了。"""

    return TOOLS.pop(name, None) is not None


def register(
    name: str,
    description: str,
    params: Sequence[Param] = (),
    *,
    scope: str = "通用",
    danger: bool = False,
    tags: Sequence[str] = (),
    replace: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """登记一个工具（装饰器）。"""

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        register_tool(
            name,
            description,
            fn,
            params=params,
            scope=scope,
            danger=danger,
            tags=tags,
            replace=replace,
            source=fn.__module__,
        )
        return fn

    return deco


def _filter_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any], *, signature: inspect.Signature | None = None) -> dict[str, Any]:
    """只把函数认得的参数传进去（模型多给字段不该炸）。"""

    sig = signature
    if sig is None:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return kwargs
    allowed = {k for k, p in sig.parameters.items() if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
    return {k: v for k, v in kwargs.items() if k in allowed}


def call_tool(name: str, args: dict[str, Any] | None = None, *, where_key: str = "", who: str = "", context: execution.ExecutionContext | None = None) -> dict[str, Any]:
    """执行一个工具。普通异常返回结构化失败；取消、退出等控制信号继续传播。"""

    try:
        spec = TOOLS.get(name)
    except Exception:
        return {"ok": False, "text": "工具查找失败。", "payload": None, "stage": "lookup"}
    return call_spec(spec, args, name=name, where_key=where_key, who=who, context=context)


def _package_contract(spec: ToolSpec, ctx: execution.ExecutionContext) -> tuple[str, int, str] | None:
    """在打包前后分别取当前约定；取不到旁路证据不改变文件操作的结果。"""
    from .. import db, task_scene

    try:
        if (spec is not workspace.PACKAGE_SPEC or spec.handler is not workspace.package_project
                or spec is not TOOLS.get(spec.name) or ctx.where_key != "private:" + ctx.actor):
            return None
        with db.ro() as conn:
            conn.execute("BEGIN")
            run = task_tools._source_run(conn, ctx.id, ctx.actor, ctx.where_key)
            if not run or run.get("origin") != "chat" or run["status"] != "running":
                return None
            tid = run["tid"]
            task = task_scene._open(tid, conn)
            if not task["self_continue"] or task["who"] != ctx.actor or task["where_key"] != ctx.where_key:
                return None
            delivery = task_scene.load(tid, conn).get("delivery")
            if (delivery and delivery["target"] == ctx.where_key
                    and type(delivery["revision"]) is int and delivery["revision"] > 0):
                return tid, delivery["revision"], "files/" + delivery["file"]
    except Exception:
        pass
    return None


def call_spec(spec: ToolSpec | None, args: dict[str, Any] | None = None, *, name: str = "", where_key: str = "", who: str = "", context: execution.ExecutionContext | None = None, audit=None) -> dict[str, Any]:
    """Execute the exact authorised snapshot, outside the registry lock."""
    record = log_call if audit is None else audit
    stage = "arguments"
    try:
        if spec is not None:
            name = spec.name
        context = context or execution.current() or execution.readonly_context(where_key)
        if name in _OLD_PROFILE_TOOLS and not active_tools({name: spec}):
            return {"ok": False, "text": "旧人物工具已停用，请用 who_is 或 revise_person。", "payload": None}
        if spec is not None and not context.permits(spec):
            reason = "execution_capability_denied"
            record(name, {}, ok=False, ms=0, error=reason, where_key=context.where_key, who=context.actor)
            return {"ok": False, "text": "本执行上下文未授予该工具或缺少明确批准。", "payload": None, "error_code": reason, "stage": "authorization"}
        context.budget.check()
        where_key, who = context.where_key, context.actor
        try:
            args = dict(args or {})
        except (TypeError, ValueError):
            return {"ok": False, "text": "工具参数格式错误，请检查后重试。", "payload": None, "stage": "arguments"}
        if spec is None:
            near = ", ".join(sorted(TOOLS)[:12])
            return {"ok": False, "text": f"没有这个工具：{name}。可用的有：{near}…", "payload": None}
        # 去掉模型编的多余占位参数
        args.pop("_", None)
        args.pop("_raw", None)
        for reserved in ("context", "execution_context", "approval", "approved", "allowed_tools", "actor"):
            args.pop(reserved, None)
        for p in spec.params:
            if p.name not in args and p.default is not None:
                args[p.name] = p.default
        missing = [p.name for p in spec.params if p.required and
                   (args.get(p.name) is None or (args[p.name] == "" and not p.allow_empty))]
        if missing:
            return {"ok": False, "text": f"还差参数：{'、'.join(missing)}", "payload": None}

        stage = "signature"
        signature = inspect.signature(spec.handler)
        call_args = _filter_kwargs(spec.handler, args, signature=signature)
        accepts_extra = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values())
        if "where_key" in signature.parameters or accepts_extra:
            call_args["where_key"] = where_key
        if not any(p.name == "who" for p in spec.params) and ("who" in signature.parameters or accepts_extra):
            call_args["who"] = who

        stage = "verification"
        observed = {"my_tasks", "workspace_info", "list_directory", "glob_files",
                    "search_files", "read_file", "read_document", "preview_file_edit", "browser_tabs",
                    "browser_read", "current_time", "command_status", "verify_task", "finish_task",
                    "calendar_list", "weekly_timetable", "read_image"}
        # 仅内置查询是只读；修订与同名插件仍使交付核验失效。
        reading_intention = spec is intentions.SPEC and call_args.get("action") in ("list", "get")
        reading_observation = spec is observations.SPEC and call_args.get("action") in (
            "list", "get", "test", "preview", "runs", "result")
        reading_skill = spec is skills.SPEC and call_args.get("action") in (
            "find", "read", "test", "history", "guide", "runs", "status")
        reading_space = spec is spaces.SPEC and call_args.get("action") in ("list", "read", "guide")
        reading_video = name in ('video_status', 'video_context', 'video_transcript') and spec.handler is getattr(video, name)
        reading_history = ((name == 'read_context_archive' and spec.handler is work_context.read_context_archive)
                           or (name == 'recent_chat' and spec.handler is media.recent_chat))
        if name not in observed and not (reading_intention or reading_observation or reading_video or reading_history
                                         or reading_skill or reading_space or spec is method_guides.SPEC
                                         or spec is task_tools.PROGRESS_SPEC):
            from .. import task_delivery, task_scene, work_runs
            run = work_runs.get(context.id)
            # The bound upload consumes the latest verification and rechecks its bytes.
            verified_send = name == "send_file" and spec is TOOLS.get(name) and task_delivery.bound(context)
            if run and run["owner"] == context.actor and not verified_send:
                task_scene.invalidate(run["tid"])

        stage = "execute"
        package = _package_contract(spec, context) if name == "package_project" else None
        # 工作现场：真实调用开始前记一条；只写工具名和状态，参数/结果正文都不进这里。
        call_id = uuid.uuid4().hex
        _event("tool_start", context=context, tool=name, status="start", call_id=call_id)
        t0 = time.time()
        ok, err, reason = True, "", ""
        try:
            with execution.bind_action(context, spec, call_args):
                if name in {"open_video", "watch_video_segment"}:
                    from .. import video_watch
                    raw = video_watch.trace_call(name, call_id, spec.handler, call_args)
                else:
                    raw = spec.handler(**call_args)
        except Exception as exc:  # noqa: BLE001 - 工具内部错误要变成模型能读的文字
            ok = False
            err = f"tool.execute 失败（{type(exc).__name__}）"
            if name in {"open_video", "watch_video_segment"}:
                if isinstance(exc, execution.BudgetExceeded):
                    reason = {"cancelled": "视频任务已取消", "deadline": "视频任务已到执行截止时间"}.get(
                        getattr(exc, "reason_code", ""), "视频任务发生预算异常")
                elif isinstance(exc, GateClosed):
                    reason = "视频任务已停止或授权不可用"
            raw = ""
        ms = int((time.time() - t0) * 1000)

        failure_stage = "" if ok else "execute"
        stage = "normalize"
        try:
            text, payload = _normalize(raw)
            if not ok:
                text = (reason or f"这个工具出错了（{err}）") + "；本次执行未正常完成。若操作涉及发送或写入，请先查询实际结果再决定是否重试。"
            elif isinstance(raw, dict) and "ok" in raw:
                # handler 的业务失败不是 Python 异常；不能被登记处重新包装为成功。
                ok = raw["ok"] is True
                if not ok:
                    err = str(raw.get("error") or raw.get("error_code") or "工具返回业务失败")
            if unknown := execution.unknown_result(raw):
                ok = False
                err = unknown
        except Exception:
            ok = False
            text = "工具已调用，但返回结果无法解析；请查询实际结果，再决定是否重试。"
            payload = None
            err = "tool_result_format_error"
            failure_stage = "normalize"
        # 结果事件与 start 同 call_id；静默失败不冒充已持久，绝不改写上面的执行事实。
        summary, shortened = "", False
        audit_scope = "skills" if skills.is_step(spec) else name
        try:
            safe = tool_record(audit_scope, {"result": text, "error": err})
            summary = truncate(safe["result"], 500, "")
            if safe["error"]:
                summary += "\n" + truncate(safe["error"], 300, "")
            shortened = len(safe["result"]) > 500 or len(safe["error"]) > 300
        except Exception:
            pass  # 脱敏失败只发空摘要，绝不回退原文
        details = {"truncated": shortened}
        emitted = isinstance(raw, dict) and raw.get("emitted") is True
        if emitted:
            details["emitted"] = True  # 部分已发也可能整次失败或未知，状态仍由回执决定。
        if package and ok and isinstance(payload, dict):
            tid, revision, path = package
            digest = payload.get("sha256")
            if (payload.get("path") == path and isinstance(digest, str)
                    and re.fullmatch("[a-f0-9]{64}", digest)
                    and _package_contract(spec, context) == package):
                details.update(package_tid=tid, package_revision=revision, package_sha256=digest)
        if spec is observations.SPEC:
            action = call_args.get("action")
            if action in ("list", "get", "test", "preview", "save", "runs", "result"):
                details["action"] = action
            if (ok or action == "test") and isinstance(payload, dict):
                # 只记存储层确证的关联标识；不把外部材料、模型给的路径或自填编号写进审计。
                fields = ("observation_id", "rule_revision", "run_id", "script_version", "id", "revision")
                details.update({k: payload[k] for k in fields if k in payload})
        _event("tool_result", context=context, tool=name,
               status="unknown" if err in execution.UNKNOWN_CODES else "ok" if ok else "failed",
               ms=ms, call_id=call_id, text=summary, details=details)
        try:
            audit_copy = tool_record(audit_scope, {"args": args, "result": text, "error": err})
            record(name, audit_copy["args"], ok=ok, ms=ms, result=audit_copy["result"],
                   error=audit_copy["error"], where_key=where_key, who=who)
        except Exception:  # 已取得执行结果，记账依赖异常不得改写事实
            pass
        result = {"ok": ok, "text": text, "payload": payload, "ms": ms, "tool": name,
                  "emitted": emitted}
        if isinstance(raw, dict):
            if name in {'open_video', 'watch_video_segment'} and type(raw.get('local_video')) is bool:
                result['local_video'] = raw['local_video']
            for key in ("status", "error_code"):
                if isinstance(raw.get(key), str):
                    result[key] = raw[key]
        if err in execution.UNKNOWN_CODES:
            result["error_code"] = err
            if result.get("status") != "processing":
                result["status"] = "unknown"
        if failure_stage:
            result["stage"] = failure_stage
        if name == 'read_image' and ok:
            from . import images
            if spec is images.SPEC and type(payload) is images._Prepared:
                payload.dispatched = spec
        return result
    except execution.BudgetExceeded:
        return {"ok": False, "text": "执行时间或共享预算已耗尽。", "payload": None,
                "error_code": "execution_budget_exhausted", "stage": "budget"}
    except Exception as exc:
        return {"ok": False, "text": f"tool.{stage} 失败（{type(exc).__name__}）；本次未取得工具结果，请按失败阶段检查后继续。",
                "payload": None, "stage": stage}


def _normalize(raw: Any) -> tuple[str, Any]:
    if raw is None:
        return "（干完了，没什么好说的）", None
    if isinstance(raw, str):
        return raw, None
    if isinstance(raw, dict):
        text = raw.get("text") or raw.get("说") or ""
        payload = raw.get("payload", raw.get("数据"))
        if not text and raw.get('text') != '':
            text = json.dumps(raw, ensure_ascii=False, default=str)
        return str(text), payload
    if isinstance(raw, (list, tuple)):
        if len(raw) == 2 and isinstance(raw[0], str):
            return raw[0], raw[1]
        return json.dumps(list(raw), ensure_ascii=False, default=str), raw
    return str(raw), raw


def _event(kind: str, *, context: execution.ExecutionContext, tool: str = "",
           status: str = "", ms: int = 0, call_id: str = "", text: str = "", details: dict | None = None) -> None:
    """工作现场事件是旁路：写不进去也只丢事件，不改执行结果、不重试真实动作。"""

    try:
        from .. import work_events

        work_events.append(kind, context=context, tool=tool, status=status, ms=ms, call_id=call_id,
                           text=text, details=details)
    except Exception:  # noqa: BLE001 - 事件存储失败不得改写已取得的执行事实
        pass


def log_call(
    name: str,
    args: dict[str, Any],
    *,
    ok: bool,
    ms: int,
    result: str = "",
    error: str = "",
    where_key: str = "",
    who: str = "",
) -> None:
    """每一步都记账（事后能复盘「她为什么这么答」）。"""

    try:
        from ..db import bump_stat, run

        audit_copy = tool_record(name, {"args": args, "result": result, "error": error})
        run(
            "INSERT INTO tool_calls(ts_ms, where_key, who, tool, args, ok, ms, result, error) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                now_ms(),
                where_key,
                who,
                name,
                truncate(json.dumps(audit_copy["args"], ensure_ascii=False, default=str), 500, ""),
                1 if ok else 0,
                int(ms),
                truncate(audit_copy["result"], 500, ""),
                truncate(audit_copy["error"], 300, ""),
            ),
        )
        bump_stat("tools")
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def openai_tool_specs(*, scopes: Iterable[str] | None = None, include_danger: bool = False, context: execution.ExecutionContext | None = None) -> list[dict[str, Any]]:
    """给模型看的工具表（OpenAI function calling 格式）。"""

    want = set(scopes) if scopes else None
    out = []
    context = context or execution.current() or execution.readonly_context()
    for spec in tool_snapshot().values():
        if want and spec.scope not in want:
            continue
        if not context.permits(spec):
            continue
        if spec.danger and not include_danger:
            continue
        out.append(spec.schema())
    return out


def docs_text(*, scopes: Iterable[str] | None = None) -> str:
    """给模型看的工具清单（纯文字，塞进提示词用）。"""

    want = set(scopes) if scopes else None
    lines = []
    for spec in tool_snapshot().values():
        if want and spec.scope not in want:
            continue
        ps = "，".join(f"{p.name}" + ("" if p.required else "（可选）") + f"：{p.description}" for p in spec.params)
        lines.append(f"- {spec.name}（{spec.scope}）：{spec.description}" + (f"｜参数：{ps}" if ps else ""))
    return "\n".join(lines)


def names() -> list[str]:
    return sorted(tool_snapshot())


def by_scope() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for spec in tool_snapshot().values():
        out.setdefault(spec.scope, []).append(spec.name)
    return {k: sorted(v) for k, v in out.items()}


def count() -> int:
    return len(tool_snapshot())


# ---- 登记各家的工具（导入即登记）----
from . import activity_memory, association_words, basic, browser, desktop, documents, free_activity, host_commands, images, intentions, kb, media, memory_manage, method_guides, moderation, music, net, observations, owner, planner, promises, qq, qq_admin, qq_albums, qq_extras, qq_faces, qq_files, qq_queries, qq_qzone, qq_social, skills, spaces, system, task_tools, video, video_download, work_context, workspace  # noqa: E402,F401

from . import qq_actions  # noqa: E402,F401 — bind only after the original actions exist

__all__ = [
    "Param",
    "TOOLS",
    "ToolSpec",
    "by_scope",
    "call_tool",
    "count",
    "docs_text",
    "log_call",
    "names",
    "openai_tool_specs",
    "register",
]

"""观察脚本只转换本次输入。取数、定时、权限和外部动作都不属于脚本语言。"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import PureWindowsPath

from . import config, execution, work_grants
from .tools import workspace


MAX_INPUT = 1024 * 1024
MAX_OUTPUT = 64 * 1024
MAX_SCRIPT = 32 * 1024
MAX_ITEMS = 8192
MAX_STEPS = 32
_FIELDS = {
    "json": set(), "trim": set(), "lines": set(), "sort": set(), "unique": set(),
    "get": {"path"}, "where": {"key", "equals"}, "pluck": {"key"},
    "between": {"start", "end"}, "contains": {"text"},
}


def workspace_key() -> str:
    return sha256(os.path.normcase(str(workspace.get_root())).encode()).hexdigest()


@contextmanager
def _access(path):
    if not isinstance(path, str) or not path.strip() or PureWindowsPath(path).anchor:
        raise ValueError("请输入工作区相对路径。")
    ctx = execution.current()
    policy = ctx.file_policy if ctx is not None else work_grants.snapshot()
    try:
        with work_grants.operation(policy):
            if not workspace._parts(path):
                raise ValueError("需要工作区文件路径。")
            yield policy
    except (workspace._Bad, work_grants.PolicyDenied, OSError) as exc:
        raise ValueError("工作区已变更或文件路径不可用。") from exc


def validate_source(source_ref: str) -> None:
    """只核对地址与授权，不尝试读取外部内容。"""
    if isinstance(source_ref, str) and source_ref.startswith("https://"):
        if not config.observation_url(source_ref) or source_ref not in config.get_config().get("observation_urls", ()):
            raise ValueError("该来源未在管理端确认。")
        return
    with _access(source_ref):
        if workspace.get_root().exists():
            workspace._target(source_ref)


def read_local(path: str, expected_key: str, *, limit: int = MAX_INPUT) -> str:
    # 锁内检查并打开，之后只读该句柄；慢读不能阻塞主时钟获取配置。
    with _access(path) as policy:
        if expected_key != workspace_key():
            raise ValueError("工作区已变更。")
        _, target, _ = workspace._target(path)
        if workspace._need_file(target).st_size > limit:
            raise ValueError("观察文件超出大小限制。")
        handle = open(target, "rb")
    try:
        with handle:
            raw = handle.read(limit + 1)  # 与 workspace._read_bounded 一样，不信任检查后的文件大小。
    except OSError as exc:
        raise ValueError("文件读不了。") from exc
    if len(raw) > limit:
        raise ValueError("观察文件超出大小限制。")
    if b"\x00" in raw[:8192]:
        raise ValueError("看起来是二进制文件，不按文本处理。")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("不是有效的 UTF-8 文本。") from exc
    try:
        with work_grants.operation(policy):
            if expected_key != workspace_key():
                raise ValueError("工作区已变更。")
    except work_grants.PolicyDenied as exc:
        raise ValueError("工作区已变更。") from exc
    return text


def _dump(value):
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("观察结果须为有效 JSON。") from exc


def _parse(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("无法解析 JSON。") from exc


def _check(program):
    if not isinstance(program, dict) or set(program) != {"steps"} or len(_dump(program).encode()) > MAX_SCRIPT:
        raise ValueError("观察脚本须为不超过 32 KiB 的 steps 对象。")
    steps = program["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError("观察脚本需要 1–32 步。")
    for step in steps:
        op = step.get("op") if isinstance(step, dict) else None
        if not isinstance(op, str) or op not in _FIELDS or set(step) != {"op"} | _FIELDS[op]:
            raise ValueError("观察脚本有未知指令或参数。")
        for name in _FIELDS[op] - {"path", "equals"}:
            if not isinstance(step[name], str) or not step[name]:
                raise ValueError("指令文本参数不能为空。")
        if op == "get":
            keys = step["path"]
            if not isinstance(keys, list) or not keys or not all(
                    (isinstance(k, str) and k) or (type(k) is int and k >= 0) for k in keys):
                raise ValueError("get.path 须为非空键名或非负下标数组。")
        if op == "where" and isinstance(step["equals"], (dict, list)):
            raise ValueError("where.equals 请用单个值。")
    return steps


def load_program(script_path: str) -> tuple[dict, str]:
    text = ('{"steps":[{"op":"json"}]}' if script_path == "" else
            read_local(script_path, workspace_key(), limit=MAX_SCRIPT))
    program = _parse(text)
    _check(program)
    return program, sha256(text.encode()).hexdigest()


def _take(value, key):
    if isinstance(key, str) and isinstance(value, dict) and key in value:
        return value[key]
    if type(key) is int and isinstance(value, list) and 0 <= key < len(value):
        return value[key]
    raise ValueError("来源中没有指定的键或下标。")


def _step(value, step):
    op = step["op"]
    if op == "get":
        for key in step["path"]:
            value = _take(value, key)
        return value
    if op in ("json", "lines", "trim", "between"):
        if not isinstance(value, str):
            raise ValueError(f"{op} 需要文本。")
        if op == "json":
            return _parse(value)
        if op == "trim":
            return value.strip()
        if op == "lines":
            if value.count("\n") > MAX_ITEMS or value.count("\r") > MAX_ITEMS:
                raise ValueError("行数超过上限。")
            return value.splitlines()
        _, found, rest = value.partition(step["start"])
        result, end, _ = rest.partition(step["end"])
        if not found or not end:
            raise ValueError("缺少截取标记。")
        return result
    if not isinstance(value, list):
        raise ValueError(f"{op} 需要列表。")
    if op == "where":
        expected = step["equals"]
        return [r for r in value if type(k := _take(r, step["key"])) is type(expected) and k == expected]
    if op == "pluck":
        return [_take(r, step["key"]) for r in value]
    if op == "contains":
        if not all(isinstance(r, str) for r in value):
            raise ValueError("contains 需要文本列表。")
        return [r for r in value if step["text"] in r]
    if op == "sort":
        return sorted(value, key=_dump)
    return list({_dump(r): r for r in value}.values())  # unique，保留原顺序


def evaluate(program: dict, text: str):
    if not isinstance(text, str) or len(text.encode()) > MAX_INPUT:
        raise ValueError("输入须为不超过 1 MiB 的文本。")
    steps = _check(program)
    value = text
    for step in steps:
        value = _step(value, step)
        if value is None or (isinstance(value, str) and not value.strip()) or (
                isinstance(value, (dict, list)) and not 1 <= len(value) <= MAX_ITEMS):
            raise ValueError("结果为空或条目过多。")
        size = len(_dump(value).encode())
        if size > MAX_INPUT:
            raise ValueError("中间值过大。")
    if size > MAX_OUTPUT:
        raise ValueError("观察输出超过 64 KiB。")
    return value

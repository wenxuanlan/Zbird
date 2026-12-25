"""观察脚本只转换本次输入。取数、定时、权限和外部动作都不属于脚本语言。"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import PureWindowsPath
import time
from xml.etree import ElementTree as ET

from . import config, execution, work_grants
from .tools import workspace


MAX_INPUT = 1024 * 1024
MAX_OUTPUT = 64 * 1024
MAX_SCRIPT = 32 * 1024
MAX_ITEMS = 8192
MAX_STEPS = 32
_FIELDS = {
    "json": set(), "trim": set(), "lines": set(), "sort": set(), "unique": set(), "feed_ids": set(),
    "get": {"path"}, "where": {"key", "equals"}, "pluck": {"key"},
    "between": {"start", "end"}, "contains": {"text"}, "html_links": {"prefix"},
}
_TYPES = {str: "文本", list: "列表", dict: "对象", int: "数字", float: "数字", bool: "布尔", type(None): "空值"}
_EXPECTED = {"指令对象", "文本", "对象", "列表", "文本列表", "单个值", "非空结果", "有效 JSON", "限额内的结果"}
_REASONS = {
    "未知指令或参数", "指令文本参数不能为空", "get.path 须为非空键名或非负下标数组", "where.equals 请用单个值",
    "输入类型不符", "无法解析 JSON", "缺少键或下标", "行数超过上限", "缺少截取标记", "列表含非文本项",
    "结果为空", "条目过多", "观察结果须为有效 JSON", "中间值过大", "观察输出超过 64 KiB",
    "订阅源禁止 DTD 或实体定义", "无法解析订阅源 XML", "仅支持 RSS 2.0 或 Atom 1.0",
}


def diagnostic_text(diagnostic) -> str:
    """历史、列表只复述步骤号和固定词表，不接收原始异常、指令参数或中间值。"""
    if type(diagnostic) is not dict or diagnostic.keys() != {"step", "op", "expected", "actual", "reason"}:
        return ""
    step = diagnostic["step"]
    op, expected, actual, reason = (diagnostic[k] for k in ("op", "expected", "actual", "reason"))
    if (type(step) is not int or not 1 <= step <= MAX_STEPS
            or not all(type(x) is str for x in (op, expected, actual, reason))
            or (op not in _FIELDS and op != "未知") or expected not in _EXPECTED
            or (actual not in _TYPES.values() and actual != "未知") or reason not in _REASONS):
        return ""
    return f"第 {step} 步 {op}：期望{expected}，实际{actual}；{reason}。"


class InputError(ValueError):
    """尚无步骤号时，只向试跑方报告解释器给出的固定格式错误。"""


class StaleSource(ValueError):
    """本地来源过期或文件修改时间明显晚于系统时间。"""


class StepError(ValueError):
    def __init__(self, step, op, expected, value, reason):
        self.diagnostic = dict(step=step, op=op if isinstance(op, str) and op in _FIELDS else "未知",
                               expected=expected, actual=_TYPES.get(type(value), "未知"), reason=reason)
        super().__init__(diagnostic_text(self.diagnostic))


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
            raise ValueError("该来源未在管理端确认。请主人在「允许持续观察的公开 HTTPS 地址」确认完整地址。"
                             '详见 read_method {"name":"attention","section":"来源与时效"}。')
        return
    with _access(source_ref):
        if workspace.get_root().exists():
            workspace._target(source_ref)


def validate_freshness(source_ref: str, program: dict) -> None:
    if isinstance(source_ref, str) and source_ref.startswith("https://") and "max_age_ms" in program:
        raise ValueError("max_age_ms 只用于工作区文件，直接观察 HTTPS 时请去掉该字段。")


def _check_max_age(value) -> None:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise InputError("max_age_ms 须为不超过 9223372036854775807 的正整数。")


def read_local(path: str, expected_key: str, *, limit: int = MAX_INPUT, max_age_ms: int | None = None) -> str:
    if max_age_ms is not None:
        _check_max_age(max_age_ms)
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
            if max_age_ms is not None:
                modified_ns = os.fstat(handle.fileno()).st_mtime_ns
                age_ns = time.time_ns() - modified_ns
                if not -60_000_000_000 <= age_ns <= max_age_ms * 1_000_000:
                    raise StaleSource("观察文件已过期或修改时间异常。")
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
        raise InputError("观察结果须为有效 JSON。") from exc


def _size(value):
    try:
        return len(_dump(value).encode())
    except UnicodeError:
        raise InputError("观察结果须为有效 JSON。") from None


def _parse(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InputError("无法解析 JSON。") from exc


def _check(program):
    if (not isinstance(program, dict) or set(program) not in ({"steps"}, {"steps", "max_age_ms"})
            or _size(program) > MAX_SCRIPT):
        raise InputError("观察脚本须为不超过 32 KiB 的 steps 对象。")
    if "max_age_ms" in program:
        _check_max_age(program["max_age_ms"])
    steps = program["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise InputError("观察脚本需要 1–32 步。")
    for index, step in enumerate(steps, 1):
        op = step.get("op") if isinstance(step, dict) else None
        if not isinstance(op, str) or op not in _FIELDS or set(step) != {"op"} | _FIELDS[op]:
            raise StepError(index, op, "指令对象", step, "未知指令或参数")
        for name in _FIELDS[op] - {"path", "equals"}:
            if not isinstance(step[name], str) or not step[name]:
                raise StepError(index, op, "文本", step[name], "指令文本参数不能为空")
        if op == "get":
            keys = step["path"]
            if not isinstance(keys, list) or not keys or not all(
                    (isinstance(k, str) and k) or (type(k) is int and k >= 0) for k in keys):
                raise StepError(index, op, "列表", keys, "get.path 须为非空键名或非负下标数组")
        if op == "where" and isinstance(step["equals"], (dict, list)):
            raise StepError(index, op, "单个值", step["equals"], "where.equals 请用单个值")
    return steps


def load_program(script_path: str) -> tuple[dict, str]:
    text = ('{"steps":[{"op":"json"}]}' if script_path == "" else
            read_local(script_path, workspace_key(), limit=MAX_SCRIPT))
    program = _parse(text)
    _check(program)
    return program, sha256(text.encode()).hexdigest()


def _take(value, key, index, op):
    if isinstance(key, str) and isinstance(value, dict) and key in value:
        return value[key]
    if type(key) is int and isinstance(value, list) and 0 <= key < len(value):
        return value[key]
    container = dict if isinstance(key, str) else list
    raise StepError(index, op, _TYPES[container], value,
                    "缺少键或下标" if isinstance(value, container) else "输入类型不符")


class _HTMLLinks(HTMLParser):
    def __init__(self, prefix: str):
        super().__init__()
        self.prefix = prefix
        self.links: dict[str, None] = {}

    def handle_starttag(self, tag, attrs):
        # 最多保留一项超额结果，交给 evaluate 统一诊断。
        if tag != "a" or len(self.links) > MAX_ITEMS:
            return
        href = next((value for name, value in attrs if name == "href"), None)
        if href and href.startswith(self.prefix):
            self.links[href] = None


_ATOM = "{http://www.w3.org/2005/Atom}"


class _ForbiddenDTD(ValueError):
    pass


class _FeedTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        # 在解析内部子集前拒绝整个 DTD，不能等实体展开后再检查。
        raise _ForbiddenDTD


def _entry_id(entry, atom: bool) -> str:
    primary = entry.find(_ATOM + "id" if atom else "guid")
    if primary is not None and not len(primary) and (key := (primary.text or "").strip()):
        return key
    for link in entry.iterfind(_ATOM + "link" if atom else "link"):
        if len(link) or (atom and link.get("rel", "alternate") != "alternate"):
            continue
        value = link.get("href") if atom else link.text
        if value and value.strip():
            return value.strip()
    return ""


def _feed_ids(text: str, index: int) -> list[str]:
    try:
        # 输入已经是文本，不让 XML 解析器把夹有 NUL 的内容重判为 UTF-16。
        if "\x00" in text:
            raise ET.ParseError
        root = ET.fromstring(text, parser=ET.XMLParser(target=_FeedTree()))
    except _ForbiddenDTD:
        raise StepError(index, "feed_ids", "文本", text, "订阅源禁止 DTD 或实体定义") from None
    except ET.ParseError:
        raise StepError(index, "feed_ids", "文本", text, "无法解析订阅源 XML") from None

    atom = root.tag == _ATOM + "feed"
    if atom:
        entries = root.iterfind(_ATOM + "entry")
    elif root.tag == "rss" and root.get("version") == "2.0" and len(root.findall("channel")) == 1:
        entries = root.iterfind("channel/item")
    else:
        raise StepError(index, "feed_ids", "文本", text, "仅支持 RSS 2.0 或 Atom 1.0")

    # 按源条目计数，缺标识和重复项也占限额；空结果由 evaluate 统一报错。
    keys = {}
    for count, entry in enumerate(entries, 1):
        if count > MAX_ITEMS:
            raise StepError(index, "feed_ids", "限额内的结果", text, "条目过多")
        if key := _entry_id(entry, atom):
            keys[key] = None
    return list(keys)


def _step(value, step, index):
    op = step["op"]
    if op == "get":
        for key in step["path"]:
            value = _take(value, key, index, op)
        return value
    if op in ("json", "lines", "trim", "between", "html_links", "feed_ids"):
        if not isinstance(value, str):
            raise StepError(index, op, "文本", value, "输入类型不符")
        if op == "json":
            try:
                return _parse(value)
            except ValueError:
                raise StepError(index, op, "文本", value, "无法解析 JSON") from None
        if op == "trim":
            return value.strip()
        if op == "feed_ids":
            return _feed_ids(value, index)
        if op == "html_links":
            parser = _HTMLLinks(step["prefix"])
            parser.feed(value)
            parser.close()
            return list(parser.links)
        if op == "lines":
            if value.count("\n") > MAX_ITEMS or value.count("\r") > MAX_ITEMS:
                raise StepError(index, op, "文本", value, "行数超过上限")
            return value.splitlines()
        _, found, rest = value.partition(step["start"])
        result, end, _ = rest.partition(step["end"])
        if not found or not end:
            raise StepError(index, op, "文本", value, "缺少截取标记")
        return result
    if not isinstance(value, list):
        raise StepError(index, op, "文本列表" if op == "contains" else "列表", value, "输入类型不符")
    if op == "where":
        expected = step["equals"]
        return [r for r in value if type(k := _take(r, step["key"], index, op)) is type(expected) and k == expected]
    if op == "pluck":
        return [_take(r, step["key"], index, op) for r in value]
    if op == "contains":
        if not all(isinstance(r, str) for r in value):
            raise StepError(index, op, "文本列表", value, "列表含非文本项")
        return [r for r in value if step["text"] in r]
    if op == "sort":
        return sorted(value, key=_dump)
    return list({_dump(r): r for r in value}.values())  # unique，保留原顺序


def evaluate(program: dict, text: str):
    try:
        valid = isinstance(text, str) and len(text.encode()) <= MAX_INPUT
    except UnicodeError:
        valid = False
    if not valid:
        raise InputError("输入须为不超过 1 MiB 的文本。")
    steps = _check(program)
    value = text
    for index, step in enumerate(steps, 1):
        op = step["op"]
        value = _step(value, step, index)
        if value is None or (isinstance(value, str) and not value.strip()) or (
                isinstance(value, (dict, list)) and not value):
            raise StepError(index, op, "非空结果", value, "结果为空")
        if isinstance(value, (dict, list)) and len(value) > MAX_ITEMS:
            raise StepError(index, op, "限额内的结果", value, "条目过多")
        try:
            size = _size(value)
        except ValueError:
            raise StepError(index, op, "有效 JSON", value, "观察结果须为有效 JSON") from None
        if size > MAX_INPUT:
            raise StepError(index, op, "限额内的结果", value, "中间值过大")
    if size > MAX_OUTPUT:
        raise StepError(index, op, "限额内的结果", value, "观察输出超过 64 KiB")
    return value

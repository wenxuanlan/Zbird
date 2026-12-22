"""内置规范方法与按内容版本保存的工作区副本。不向日常上下文注入正文。"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import re
import stat

from . import execution, work_grants
from .paths import get_paths

_BUILTINS = Path(__file__).with_name("guides")
NAMES = ("attention", "phone", "library")
_VERSION = re.compile(r"[0-9a-f]{64}")
_PAGE = 2400
_HINTS = (
    ("视频与片源", ("视频", "片源", "分镜", "字幕", "转写", "电影")),
    ("脚本与批处理", ("脚本", "批处理", "命令", "程序", "抓取")),
    ("失败与续接", ("失败", "超时", "中断", "错误", "续接", "没反应")),
    ("经验与技能", ("经验", "技能", "流程", "工作流")),
    ("探索与意向", ("意向", "想法", "探索", "关注目标")),
    ("知识维护", ("知识库", "知识文库", "方法手册", "术语")),
)


@contextmanager
def _workspace(*, write=False):
    """沿用工作区文件操作锁；旧执行来源不跟随配置切换到另一个根。"""
    context = execution.current()
    policy = context.file_policy if context is not None else work_grants.snapshot()
    try:
        with work_grants.operation(policy, write=write):
            yield get_paths().method_guides_dir
    except work_grants.PolicyDenied as exc:
        raise ValueError("工作区已切换，请重新打开规范方法。") from exc
    except OSError as exc:
        raise ValueError(f"读写规范方法失败（{type(exc).__name__}）。") from exc


def _check(name, version=""):
    if name not in NAMES:
        raise ValueError("没有这份规范方法。")
    if not isinstance(version, str) or (version and not _VERSION.fullmatch(version)):
        raise ValueError("请用规范方法返回的版本号。")


def _info(path: Path, *, directory=False):
    """不存在和打不开必须区分；不跟随链接、junction 或多硬链文件。"""
    for part in reversed((path, *path.parents)):
        try:
            st = part.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("规范方法路径含链接。")
    if directory:
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError("规范方法目录无效。")
    elif not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        raise ValueError("规范方法需要独立的普通文件。")
    return st


def _versions(root: Path, name: str):
    folder = root / "历史" / name
    if _info(folder, directory=True) is None:
        return
    for path in folder.iterdir():
        if path.suffix == ".md" and _VERSION.fullmatch(path.stem):
            info = _info(path)
            if info is None:
                raise ValueError("规范方法历史正在变化，请重读。")
            yield info.st_mtime_ns, path


def _sections(text):
    """只识别二级标题，代码块示例中的标题不划为章节。"""
    starts = {}
    fence = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif mark := re.match(r" {0,3}(`{3,}|~{3,})", line):
            fence = mark[1]
        elif title := re.match(r" {0,3}##[ \t]+(.+?)\s*$", line):
            key = title[1].strip()
            if key:
                starts.setdefault(key, offset)
        offset += len(line)
    return starts


def _read(root, name, version=""):
    _check(name, version)
    path = root / f"{name}.md"
    custom = _info(path) is not None
    raw = (path if custom else _BUILTINS / path.name).read_bytes()
    current = sha256(raw).hexdigest()
    if version and version != current:
        archived = root / "历史" / name / f"{version}.md"
        if _info(archived) is None:
            raise ValueError("没有这个历史版本。")
        raw = archived.read_bytes()
        if sha256(raw).hexdigest() != version:
            raise ValueError("历史文件和版本号不符。")
        current = version
        custom = raw != (_BUILTINS / path.name).read_bytes()
    text = raw.decode("utf-8")
    return dict(name=name, version=current, text=text, sections=list(_sections(text)),
                relative_path=f"{root.name}/{path.name}", custom=custom)


def read_guide(name, version="") -> dict:
    with _workspace() as root:
        return _read(root, name, version)


def current_version(name) -> str:
    _check(name)
    with _workspace() as root:
        path = root / f"{name}.md"
        return sha256((path if _info(path) else _BUILTINS / path.name).read_bytes()).hexdigest()


def history(name) -> list[str]:
    _check(name)
    with _workspace() as root:
        return [p.stem for _, p in sorted(_versions(root, name), reverse=True)]


def catalog() -> list[dict]:
    with _workspace() as root:
        return [{k: v for k, v in _read(root, name).items() if k != "text"} for name in NAMES]


def contextual_hints(query: str, context) -> str:
    """按当前句里的少量明确词本地选一个章节入口；不嵌入、不给正文、不发请求。"""
    from .tools import TOOLS
    spec = TOOLS.get("read_method")
    if (not isinstance(query, str) or spec is None or context is None or not context.permits(spec)):
        return ""
    text = query.casefold()[:1200]
    if not text.strip():
        return ""
    for section, keywords in _HINTS:
        if any(word.casefold() in text for word in keywords):
            try:
                current = get_guide("library", section, index_only=False)
            except (OSError, ValueError, RuntimeError, UnicodeError):
                return ""
            return f"可按需查阅方法：read_method(name=\"library\", section=\"{current['section']}\")。"
    return ""


def get_guide(name, section="", offset=0, *, version="", index_only=False) -> dict:
    _check(name, version)
    if not isinstance(section, str) or type(offset) is not int or offset < 0:
        raise ValueError("请用章节名和非负的续读位置。")
    row = read_guide(name)
    if (version or offset) and version != row["version"]:
        raise ValueError("续读需要当前版本号，方法变更后请重新读取。")
    text = row["text"]
    if index_only and not section:
        if "目录" in row["sections"]:
            section = "目录"
        elif row["sections"]:
            text = "可按当前章节名查阅：" + "、".join(row["sections"])
        # 没有任何章节时仍能分页读用户自定义的纯文本。
    if section:
        starts = _sections(text)
        if section not in starts:
            raise ValueError("没有这个章节，请核对章节名。")
        first = starts[section]
        text = text[first:next((p for p in starts.values() if p > first), None)]
    if offset >= len(text):
        raise ValueError("续读位置超出范围。")
    end = offset + _PAGE
    return dict(row, text=text[offset:end], section=section, next_offset=end if end < len(text) else None)


def save_guide(name, text, *, expected_version, reset=False) -> dict:
    from .tools.workspace import _atomic_write
    _check(name, expected_version)
    if not expected_version or type(reset) is not bool or not isinstance(text, str) or (not reset and not text.strip()):
        raise ValueError("请提供当前版本号和非空的规范方法正文。")
    with _workspace(write=True) as root:
        old = _read(root, name)
        if old["version"] != expected_version:
            return {"conflict": True, "current": old}
        if (reset and not old["custom"]) or (not reset and old["text"] == text):
            return old
        path = root / f"{name}.md"
        if reset:
            # 确认默认文件仍然可读，再移除当前覆盖。
            (_BUILTINS / path.name).read_text(encoding="utf-8")
        archived = root / "历史" / name / f"{expected_version}.md"
        previous = old["text"].encode("utf-8")
        if _info(archived) is None:
            archived.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(archived, previous, exclusive=False)
        elif archived.read_bytes() != previous:
            raise ValueError("原历史文件和版本号不符。")
        # 外部编辑器不遵守进程锁；写历史期间发生的改动不能丢失。
        current = _read(root, name)
        if current["version"] != expected_version or current["custom"] != old["custom"]:
            return {"conflict": True, "current": current}
        if reset:
            path.unlink()
        else:
            _atomic_write(path, text.encode("utf-8"), exclusive=False)
        return _read(root, name)


def backup_files():
    """只导出已知副本和命名规范的历史文件，不递归采集工作区。"""
    with _workspace() as root:
        for name in NAMES:
            path = root / f"{name}.md"
            if _info(path) is not None:
                yield path, f"workspace/{root.name}/{path.name}", ""
            for _, path in _versions(root, name):
                yield path, "workspace/" + path.relative_to(root.parent).as_posix(), path.stem

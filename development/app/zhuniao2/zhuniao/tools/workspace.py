"""工作目录文件工具：读写、查找、改名、丢进回收站、还原。

一根（默认取配置 workspace_dir；测试仍可 monkeypatch 模块变量 WORKSPACE_ROOT 成临时目录），
所有路径都长在根下面。
清单里的文件工具**全部 danger=True**——读也要主人点头，普通群友默认一个也用不上。

路径规则（每个操作都按同一套检查，根是硬边界）：
  正常的相对路径、根内的绝对路径都收；根外的绝对路径、UNC/设备路径、`..`、
  冒号（盘符/ADS 数据流）、NUL、Windows 保留设备名（CON/PRN/AUX/NUL/COM1..9/LPT1..9）、
  以空格或点结尾的名字，一律拒绝。
根和每个已存在的路径组件都不许是 symlink/junction/reparse；目标文件 st_nlink>1 也不收
（硬链可能把读写指到根外面去）。不存在的新路径按「最近一个存在的祖先」来验。
`.zb-trash` 是内部保留区，只有 trash_file / restore_file 能动。

写：覆盖必须先给出当前内容的 sha256（先 read_file 拿），新文件可以直建（exclusive）；
一律同目录 temp + os.replace / os.link，失败清自己的 temp，失败不动原文。
移动/丢回收站都是「先核 sha256 再动」，不覆盖目标，不递归，不碰目录。
回收到根内 `.zb-trash/<uuid>/payload`，元数据记原相对路径；restore 重新按同一套规则验证
（元数据不可信），先核 payload 的 sha256 再放回原处，不覆盖，不清垃圾。

所有返回都是 {ok, text, payload, error_code}；text 是唯一会回灌给模型的东西，
所以 sha256 / next_offset / truncated 这些关键信息都写在 text 里，不只放 payload。
列表/搜索：遍历上限 2000 项、返回 100 项，到顶显式 truncated，循环里查执行预算。

ponytail: 一个模块级 RLock 只串行本进程工具的互斥，**不是**防恶意外部进程换链接的 OS 沙箱。
这里拒链接、拒硬链，是给受控个人目录防误操作和误读，别拿它当对抗宿主恶意进程的安全边界。
"""

from __future__ import annotations

import difflib
import fnmatch
import functools
import hashlib
import io
import json
import os
import stat
import tempfile
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from threading import RLock
from typing import Any, Iterator

from .. import execution, work_grants
from ..paths import get_paths
from . import Param, TOOLS, register

WORKSPACE_TOOLS = frozenset({
    "create_project",
    "package_project",
    "workspace_info",
    "list_directory",
    "glob_files",
    "search_files",
    "read_file",
    "write_file",
    "edit_file",
    "preview_file_edit",
    "move_file",
    "trash_file",
    "restore_file",
})

# 根：默认跟配置 workspace_dir；测试 monkeypatch 这个模块变量，绝不碰真实工作目录。
WORKSPACE_ROOT: Path | None = None


def get_root() -> Path:
    """当前工作区根；模块变量优先（测试 seam），否则读配置。"""

    fixed = WORKSPACE_ROOT
    return Path(fixed) if fixed is not None else get_paths().workspace_dir

TRASH_NAME = ".zb-trash"
MAX_FILE_BYTES = 2 * 1024 * 1024   # 读写单文件上限
READ_CHARS = 2600                  # read_file 正文上限（加头部仍 < brain 3600 截断线）
TEXT_CHARS = 2800                  # 列表/搜索 text 上限
MAX_ITEMS = 2000                   # 遍历扫描项上限
MAX_RETURN = 100                   # 返回条目上限
MAX_LIMIT = 500                    # read_file 一次最多行数
MAX_LINE = 200                      # 搜索命中行回显上限
MAX_PATH = 4096
MAX_META = 64 * 1024
_SCOPE = "文件"
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

# ponytail: 只防本进程工具并发，不是 OS 级沙箱；要对抗外部恶意进程得上 ACL/隔离账户。
_LOCK = RLock()

_RESERVED = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class _Bad(Exception):
    """内部校验失败：转成结构化返回，不把外部内容带进 text。"""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.text = text


def _ok(text: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": True, "text": text, "payload": payload, "error_code": ""}


def _fail(code: str, text: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "text": text, "payload": payload, "error_code": code}


def _guard(fn):
    """把 _Bad/OSError 变成结构化失败，别把系统错误原文喂给模型。"""

    @functools.wraps(fn)
    def inner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            context = execution.current()
            policy = context.file_policy if context is not None else work_grants.snapshot()
            with work_grants.operation(policy, write=fn.__name__ in work_grants.WRITE_TOOLS):
                return fn(*args, **kwargs)
        except work_grants.PolicyDenied as exc:
            return _fail(exc.code, str(exc))
        except _Bad as exc:
            return _fail(exc.code, exc.text)
        except OSError as exc:
            return _fail("io_error", f"文件操作失败（{exc.__class__.__name__}）。")

    return inner


def _tick() -> None:
    ctx = execution.current()
    if ctx is not None:
        ctx.budget.check()


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_file_attributes", 0) & _REPARSE:
        return True
    return bool(getattr(st, "st_reparse_tag", 0))


def _root_path(*, create: bool) -> Path:
    root = get_root()
    for ancestor in root.parents:
        try:
            ancestor_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        if _is_reparse(ancestor_st):
            raise _Bad("reparse", "工作目录的上级是链接/重解析点，拒绝操作。")
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        if not create:
            raise _Bad("not_found", f"工作目录 {root} 还不存在。") from None
        # 根不存在：先看最近的已存在上级是不是链接，再创建（别沿着 junction 建出去）。
        ancestor = root.parent
        while not _exists(ancestor):
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        try:
            ancestor_st = os.lstat(ancestor)
        except OSError as exc:
            raise _Bad("io_error", "工作目录上级不可访问。") from exc
        if _is_reparse(ancestor_st):
            raise _Bad("reparse", "工作目录的上级是链接/重解析点，拒绝创建。")
        try:
            root.mkdir(parents=True, exist_ok=True)
            st = os.lstat(root)
        except OSError as exc:
            raise _Bad("io_error", f"工作目录创建失败（{exc.__class__.__name__}）。") from exc
    except OSError as exc:
        raise _Bad("io_error", "工作目录不可访问。") from exc
    if _is_reparse(st):
        raise _Bad("reparse", "工作目录本身是链接/重解析点，拒绝操作。")
    if not stat.S_ISDIR(st.st_mode):
        raise _Bad("bad_path", "工作目录不是目录。")
    return root


def _component(piece: str, *, allow_trash: bool) -> None:
    if ":" in piece:
        raise _Bad("bad_path", "路径里不能有冒号（盘符或数据流）。")
    if piece.endswith((" ", ".")):
        raise _Bad("bad_path", "名字不能以空格或点结尾。")
    if piece.split(".")[0].upper() in _RESERVED:
        raise _Bad("bad_path", f"{piece} 是 Windows 保留设备名。")
    if not allow_trash and piece.lower() == TRASH_NAME:
        raise _Bad("trash_reserved", f"{TRASH_NAME} 是回收站保留区，只能用 trash_file/restore_file。")


def _parts(raw: Any, *, allow_trash: bool = False) -> tuple[str, ...]:
    """把入参路径拆成根内相对组件；越界/怪路径在这里就拦掉。"""

    if not isinstance(raw, str) or not raw.strip():
        raise _Bad("bad_path", "路径不能为空。")
    if len(raw) > MAX_PATH or "\x00" in raw:
        raise _Bad("bad_path", "路径太长或含 NUL 字符。")
    if raw.startswith(("\\\\", "//")):
        raise _Bad("bad_path", "不接受 UNC/设备路径。")
    win = PureWindowsPath(raw)
    root = get_root()
    if win.drive:
        if win.drive.upper() != PureWindowsPath(root).drive.upper():
            raise _Bad("outside_root", "只能访问工作目录内的路径。")
        if not win.root:
            raise _Bad("bad_path", "盘符路径必须写全。")
        given = [p for p in str(win)[len(win.drive):].split("\\") if p not in ("", ".")]
        want = [p.lower() for p in root.parts[1:]]
        if [p.lower() for p in given[:len(want)]] != want:
            raise _Bad("outside_root", "只能访问工作目录内的路径。")
        tail = given[len(want):]
    else:
        if win.root:
            raise _Bad("bad_path", "不接受没有盘符的根路径。")
        tail = [p for p in raw.replace("/", "\\").split("\\") if p not in ("", ".")]
    for piece in tail:
        if piece == "..":
            raise _Bad("outside_root", "路径不能用 .. 跳出工作目录。")
        _component(piece, allow_trash=allow_trash)
    return tuple(tail)


def _target(raw: Any, *, create_root: bool = False, allow_trash: bool = False) -> tuple[Path, Path, tuple[str, ...]]:
    """解析成 (根, 目标, 组件)；逐个已存在组件检查重解析点，缺的尾巴按最近祖先算。"""

    parts = _parts(raw, allow_trash=allow_trash)
    root = _root_path(create=create_root)
    cur = root
    for piece in parts:
        cur = cur / piece
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise _Bad("io_error", "路径不可访问。") from exc
        if _is_reparse(st):
            raise _Bad("reparse", f"路径里的 {piece} 是链接/重解析点，拒绝操作。")
    # 遍历只用来验已存在组件；目标永远按完整组件拼回去，不能丢尾巴。
    return root, root.joinpath(*parts), parts


def _rel(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        raise _Bad("outside_root", "只能访问工作目录内的路径。") from None


def _need_file(path: Path) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise _Bad("not_found", "文件不存在。") from exc
    except OSError as exc:
        raise _Bad("io_error", "文件不可访问。") from exc
    if _is_reparse(st):
        raise _Bad("reparse", "这是链接/重解析点，拒绝读写。")
    if stat.S_ISDIR(st.st_mode):
        raise _Bad("is_directory", "这是目录，不是文件。")
    if not stat.S_ISREG(st.st_mode):
        raise _Bad("not_file", "不是普通文件。")
    if st.st_nlink > 1:
        raise _Bad("hardlink", "文件有多个硬链，拒绝读写（可能指向工作目录外）。")
    return st


def _need_dir(path: Path) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise _Bad("not_found", "目录不存在。") from exc
    except OSError as exc:
        raise _Bad("io_error", "目录不可访问。") from exc
    if _is_reparse(st):
        raise _Bad("reparse", "这是链接/重解析点，拒绝操作。")
    if not stat.S_ISDIR(st.st_mode):
        raise _Bad("not_directory", "这不是目录。")
    return st


def _exists(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _Bad("io_error", "路径不可访问。") from exc


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            _tick()
            digest.update(chunk)
    return digest.hexdigest()


def _sha_arg(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 64:
        raise _Bad("bad_params", "expected_sha256 要是 64 位十六进制。")
    try:
        int(value, 16)
    except ValueError:
        raise _Bad("bad_params", "expected_sha256 要是 64 位十六进制。") from None
    return value.lower()


def _read_bounded(path: Path) -> bytes:
    st = _need_file(path)
    if st.st_size > MAX_FILE_BYTES:
        raise _Bad("too_large", f"文件 {st.st_size} 字节，超过 2MiB 上限。")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)  # 不信任 stat：多读 1 字节看有没有长大
    except OSError as exc:
        raise _Bad("io_error", "文件读不了。") from exc
    if len(data) > MAX_FILE_BYTES:
        raise _Bad("too_large", "文件在读取中变大，超过 2MiB 上限，拒绝读入。")
    return data


def _read_text(path: Path) -> tuple[bytes, str]:
    data = _read_bounded(path)
    if b"\x00" in data[:8192]:
        raise _Bad("binary", "看起来是二进制文件，不按文本处理。")
    try:
        return data, data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Bad("not_text", "不是有效的 UTF-8 文本。") from exc


def _atomic_write(path: Path, data: bytes, *, exclusive: bool) -> None:
    parent = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=".zb-tmp-", suffix=".part")
    moved = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if exclusive:
            try:
                os.link(tmp, path)  # 目标已存在就 FileExistsError，绝不覆盖
            except FileExistsError:
                raise _Bad("exists", "目标刚刚被别人建出来了，未改动。") from None
        else:
            os.replace(tmp, path)
            moved = True
    finally:
        if not moved:  # 自己的 temp 一定清掉，包括 exclusive 成功后的那一条
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _change_diff(before: str | None, after: str, rel: str) -> dict[str, Any]:
    if before is None:
        return {"diff": "diff unavailable：旧文件不是可读取的有界 UTF-8 文本。",
                "diff_truncated": False, "diff_available": False}
    chunks = []
    used = 0
    truncated = False
    for line in difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     fromfile=f"a/{rel}", tofile=f"b/{rel}"):
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        remaining = READ_CHARS - used
        chunks.append(line[:remaining])
        used += len(line)
        if used > READ_CHARS:
            truncated = True
            break
    diff = "".join(chunks)
    if truncated:
        diff += "\n…（diff truncated：已截断）"
    return {"diff": diff, "diff_truncated": truncated, "diff_available": True}


def _verified_write(target: Path, data: bytes, payload: dict[str, Any]) -> dict[str, Any]:
    expected = _sha_bytes(data)
    payload.update(sha256=None, size=len(data), expected_sha256=expected, verified=False)
    try:
        actual = _read_bounded(target)
    except (_Bad, OSError):
        result = _fail("verification_unknown", "写入已执行；verified=false；读回失败，落盘状态未知，先读文件核实，勿盲目重试。", payload)
        result["status"] = "unknown"
    else:
        digest = _sha_bytes(actual)
        payload.update(sha256=digest, size=len(actual), verified=digest == expected)
        if payload["verified"]:
            result = _ok(f"写入已核验：{payload['path']}；verified=true；{len(actual)} 字节；sha256={digest}", payload)
        else:
            result = _fail("verification_mismatch",
                           f"写入已执行但读回核验失败：{payload['path']}；verified=false；"
                           f"sha256={digest}；expected_sha256={expected}；先读文件核实，勿盲目重试。", payload)
    result["text"] += "\n请求变更 diff：\n" + payload["diff"]
    return result


def _trash_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise _Bad("trash_invalid", "trash_id 得是严格 uuid。")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise _Bad("trash_invalid", "trash_id 得是严格 uuid。") from None
    if value.lower() not in (str(parsed), parsed.hex):
        raise _Bad("trash_invalid", "trash_id 得是严格 uuid。")
    return parsed.hex


def _iter_files(base: Path, state: dict[str, bool] | None = None) -> Iterator[tuple[Path, os.stat_result]]:
    """有界、不跟链接的遍历；到 2000 项就停（state['capped'] 让调用方显式报截断）。"""

    stack = [base]
    seen = 0
    while stack:
        cur = stack.pop()
        try:
            handle = os.scandir(cur)
        except OSError:
            continue
        with handle:
            for entry in handle:
                _tick()
                seen += 1
                if seen > MAX_ITEMS:
                    if state is not None:
                        state["capped"] = True
                    return
                if entry.name.lower() == TRASH_NAME:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if _is_reparse(st):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    stack.append(Path(entry.path))
                elif stat.S_ISREG(st.st_mode):
                    yield Path(entry.path), st


def _fit(header: str, lines: list[str], footer: str = "") -> tuple[str, bool]:
    """text 有界：头部 + 若干行，超了就砍；返回 (text, 是否被 text 上限砍过)。"""

    budget = TEXT_CHARS - len(header) - len(footer) - 40
    out: list[str] = []
    used = 0
    cut = False
    for line in lines:
        cost = len(line) + 1
        if used + cost > budget:
            out.append("…（text 到上限截断，后面的条目这次没显示；请缩小 pattern/子目录再查）")
            cut = True
            break
        out.append(line)
        used += cost
    return header + ("\n" + "\n".join(out) if out else "") + footer, cut


def _scan_dir(target: Path, root: Path) -> tuple[list[dict[str, Any]], bool]:
    entries: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    try:
        handle = os.scandir(target)
    except OSError as exc:
        raise _Bad("io_error", "目录不可访问。") from exc
    with handle:
        for entry in handle:
            _tick()
            scanned += 1
            if entry.name.lower() == TRASH_NAME:
                continue
            if scanned > MAX_ITEMS or len(entries) >= MAX_RETURN:
                truncated = True
                break
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if _is_reparse(st):
                kind = "link"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
            else:
                kind = "other"
            item: dict[str, Any] = {"name": entry.name, "type": kind}
            if kind == "file":
                item["size"] = st.st_size
            entries.append(item)
    entries.sort(key=lambda item: item["name"].lower())
    return entries, truncated


def _pattern(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise _Bad("bad_params", "pattern 不能为空。")
    if len(raw) > 512 or "\x00" in raw:
        raise _Bad("bad_params", "pattern 太长或含 NUL。")
    win = PureWindowsPath(raw)
    if win.drive or win.root:
        raise _Bad("bad_params", "pattern 只能是相对模式。")
    norm = raw.replace("\\", "/")
    if ".." in norm.split("/"):
        raise _Bad("bad_params", "pattern 不能用 ..。")
    return norm.lstrip("/")


# ---------------------------------------------------------------- 只读


@register(
    "workspace_info",
    "看工作目录在哪、存不存在、有没有回收站。只读，不创建目录。",
    scope=_SCOPE,
    danger=True,
)
@_guard
def workspace_info() -> dict[str, Any]:
    with _LOCK:
        root = get_root()
        try:
            st = os.lstat(root)
        except OSError:
            return _ok(f"工作目录：{root}\n存在：否（第一次写文件时才创建）\n回收站：无",
                       {"root": str(root), "exists": False, "trash_present": False})
        reparse = _is_reparse(st)
        if reparse:
            raise _Bad("reparse", "工作目录本身是链接/重解析点，拒绝查看（避免跟到根外）。")
        if not stat.S_ISDIR(st.st_mode):
            raise _Bad("bad_path", "工作目录路径不是目录。")
        trash = _exists(root / TRASH_NAME)
        text = f"工作目录：{root}\n存在：是\n回收站：{'有' if trash else '无'}"
        return _ok(text, {"root": str(root), "exists": True, "trash_present": trash})


@register(
    "list_directory",
    "列工作目录里的一层（不递归），最多 100 项；被截断会明说。",
    [Param("path", "string", "相对路径，默认 .", default=".")],
    scope=_SCOPE,
    danger=True,
)
@_guard
def list_directory(path: str = ".") -> dict[str, Any]:
    with _LOCK:
        root, target, _ = _target(path)
        _need_dir(target)
        rel = _rel(root, target) or "."
        entries, truncated = _scan_dir(target, root)
        lines = []
        for item in entries:
            extra = f"，{item['size']} 字节" if "size" in item else ""
            lines.append(f"- {item['name']}（{item['type']}{extra}）")
        if truncated:
            head = f"{rel}：显示前 {len(entries)} 项（遍历到上限 2000 项或返回上限 100 项，已截断）；继续看请指定子目录。"
        else:
            head = f"{rel}：共 {len(entries)} 项。"
        text, cut = _fit(head, lines)
        return _ok(text, {"path": rel, "entries": entries, "truncated": truncated or cut})


@register(
    "glob_files",
    "按模式找文件（标准 fnmatch：* 会跨目录层匹配，pattern 里也可以用目录）。不跟链接。",
    [Param("pattern", "string", "如 *.md 或 sub/*.txt（相对模式，不许 ..）", required=True),
     Param("path", "string", "从哪个子目录开始，默认 .", default=".")],
    scope=_SCOPE,
    danger=True,
)
@_guard
def glob_files(pattern: str, path: str = ".") -> dict[str, Any]:
    with _LOCK:
        motif = _pattern(pattern)
        root, base, _ = _target(path)
        try:
            base_st = os.lstat(base)
        except FileNotFoundError as exc:
            raise _Bad("not_found", "起点目录不存在。") from exc
        if _is_reparse(base_st):
            raise _Bad("reparse", "起点是链接/重解析点，拒绝操作。")
        matches: list[str] = []
        truncated = False
        state = {"capped": False}
        if stat.S_ISREG(base_st.st_mode):
            candidates = [(base, base.name)]
        elif stat.S_ISDIR(base_st.st_mode):
            candidates = ((p, p.relative_to(base).as_posix()) for p, _ in _iter_files(base, state))
        else:
            raise _Bad("not_file", "起点既不是目录也不是普通文件。")
        for full, rel_from_base in candidates:
            _tick()
            if len(matches) >= MAX_RETURN:
                truncated = True
                break
            if fnmatch.fnmatch(rel_from_base, motif) or fnmatch.fnmatch(rel_from_base.rsplit("/", 1)[-1], motif):
                matches.append(_rel(root, full))
        truncated = truncated or state["capped"]
        head = (f"匹配 {len(matches)} 个文件（已到上限 100 个，结果被截断，换个更窄的 pattern/子目录）；"
                if truncated else f"匹配 {len(matches)} 个文件；")
        head += f"模式 {motif}，起点 {_rel(root, base) or '.'}。"
        texts, cut = _fit(head, [f"- {name}" for name in matches])
        return _ok(texts, {"pattern": motif, "matches": matches, "truncated": truncated or cut})


@register(
    "search_files",
    "在工作目录里按字面找子串（逐行、不跑正则），回路径和行号。非 UTF-8/超大/二进制文件跳过并计数。",
    [Param("query", "string", "要搜的字面子串", required=True),
     Param("path", "string", "从哪个子目录开始，默认 .", default="."),
     Param("limit", "int", "最多几条，默认 100", default=100)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def search_files(query: str, path: str = ".", limit: int = 100) -> dict[str, Any]:
    with _LOCK:
        if not isinstance(query, str) or not query:
            raise _Bad("bad_params", "query 不能为空。")
        if len(query) > 200:
            raise _Bad("bad_params", "query 太长。")
        cap = max(1, min(int(limit or 1), MAX_RETURN))
        root, base, _ = _target(path)
        try:
            base_st = os.lstat(base)
        except FileNotFoundError as exc:
            raise _Bad("not_found", "起点不存在。") from exc
        if _is_reparse(base_st):
            raise _Bad("reparse", "起点是链接/重解析点，拒绝操作。")
        state = {"capped": False}
        files = [(base, base_st)] if stat.S_ISREG(base_st.st_mode) else list(_iter_files(base, state))
        hits: list[dict[str, Any]] = []
        hit_files = 0
        skipped = {"not_text": 0, "large": 0, "binary": 0, "unreadable": 0}
        truncated = False
        for full, _st in files:
            _tick()
            if len(hits) >= cap:
                truncated = True
                break
            try:
                st = _need_file(full)
                if st.st_size > MAX_FILE_BYTES:
                    skipped["large"] += 1
                    continue
                data = _read_bounded(full)  # 再核一次实际读到的字节数，防 stat 后长大
            except _Bad as exc:
                skipped["large" if exc.code == "too_large" else "unreadable"] += 1
                continue
            except OSError:
                skipped["unreadable"] += 1
                continue
            if b"\x00" in data[:8192]:
                skipped["binary"] += 1
                continue
            try:
                body = data.decode("utf-8")
            except UnicodeDecodeError:
                skipped["not_text"] += 1
                continue
            digest = _sha_bytes(data)
            found_here = False
            for number, line in enumerate(body.splitlines(), 1):
                if query not in line:
                    continue
                found_here = True
                hits.append({"path": _rel(root, full), "line": number, "text": line[:MAX_LINE],
                             "sha256": digest})
                if len(hits) >= cap:
                    truncated = True
                    break
            if found_here:
                hit_files += 1
        notes = [f"跳过：非 UTF-8 {skipped['not_text']} 个、超 2MiB {skipped['large']} 个、"
                 f"二进制 {skipped['binary']} 个、读不了 {skipped['unreadable']} 个。"]
        truncated = truncated or state["capped"]
        head = f"搜索「{query}」：{len(hits)} 处匹配，{hit_files} 个文件；"
        head += (f"结果已截断（上限 {cap} 条或遍历 2000 项，继续搜请换子目录或缩小 query）。"
                 if truncated else "")
        lines = [f"- {hit['path']}:{hit['line']}: {hit['text']}" for hit in hits]
        text, cut = _fit(head + " " + notes[0], lines)
        return _ok(text, {"query": query, "matches": hits, "truncated": truncated or cut,
                          "skipped": skipped})


@register(
    "read_file",
    "分段读文本文件（UTF-8）。text 里带当前 sha256 和 next_offset，覆盖前必须先读它拿版本。",
    [Param("path", "string", "相对路径", required=True),
     Param("offset", "int", "从第几行开始，1 起", default=1),
     Param("limit", "int", "本次最多读几行，默认 100", default=100)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def read_file(path: str, offset: int = 1, limit: int = 100) -> dict[str, Any]:
    with _LOCK:
        start = int(offset or 0)
        want = int(limit or 0)
        if start < 1 or want < 1:
            raise _Bad("bad_params", "offset/limit 得是正整数。")
        want = min(want, MAX_LIMIT)
        root, target, parts = _target(path)
        if not parts:
            raise _Bad("root_immutable", "这是工作目录根，不是文件。")
        data, body = _read_text(target)
        digest = _sha_bytes(data)
        lines = body.splitlines()
        total = len(lines)
        rel = _rel(root, target)
        if start > total:
            text = (f"{rel}：共 {total} 行；offset={start} 超出范围，没有内容可读；"
                    f"文件 {len(data)} 字节；sha256={digest}；next_offset 无（已到末尾）。")
            return _ok(text, {"path": rel, "sha256": digest, "size": len(data), "offset": start,
                              "next_offset": None, "truncated": False, "total_lines": total,
                              "lines": []})
        index = start - 1
        end = min(total, index + want)
        out: list[str] = []
        used = 0
        next_offset: int | None = None
        while index < end:
            line = lines[index]
            cost = len(line) + (1 if out else 0)
            if used + cost > READ_CHARS:
                if not out:
                    raise _Bad("line_too_long",
                               f"第 {index + 1} 行有 {len(line)} 字符，超过一次能给的 {READ_CHARS} 字符预算；"
                               "read_file 不切行、也不假装读完了：用 search_files 定位子串，再从更短的行跳读。")
                next_offset = index + 1
                break
            out.append(line)
            used += cost
            index += 1
        if next_offset is None and index < total:
            next_offset = index + 1
        cut = next_offset is not None
        tail = f"还有更多：next_offset={next_offset}。" if cut else "已读到文件末尾，next_offset 无。"
        head = (f"{rel}：共 {total} 行，{len(data)} 字节，sha256={digest}；"
                f"本次 offset={start}，{len(out)} 行；{tail}")
        payload = {"path": rel, "sha256": digest, "size": len(data), "offset": start,
                   "next_offset": next_offset, "truncated": cut, "total_lines": total,
                   "lines": out}
        return _ok(head + ("\n" + "\n".join(out) if out else ""), payload)


def matches_version(path: str, digest: str, context: Any) -> bool:
    """只有原工作区授权仍有效、根未切换且字节版本一致时，才再次展示暂存材料。"""
    from . import TOOLS
    if (not isinstance(digest, str) or not context or context.grants.get("read_file") is not TOOLS.get("read_file")
            or not context.permits(TOOLS["read_file"])):
        return False
    try:
        with work_grants.operation(context.file_policy):
            with _LOCK:
                _root, target, parts = _target(path)
                if not parts:
                    return False
                data, _body = _read_text(target)
                return _sha_bytes(data) == digest
    except (OSError, PermissionError, _Bad):
        return False


# ---------------------------------------------------------------- 写


def _ensure_parents(root: Path, parts: tuple[str, ...]) -> Path:
    """逐级建/验父目录，每级都不许是链接；返回最终父目录。"""

    cur = root
    for piece in parts:
        cur = cur / piece
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            try:
                os.mkdir(cur)
            except OSError as exc:
                raise _Bad("io_error", f"建子目录 {_rel(root, cur)} 失败（{exc.__class__.__name__}）。") from exc
            continue
        except OSError as exc:
            raise _Bad("io_error", "父路径不可访问。") from exc
        if _is_reparse(st):
            raise _Bad("reparse", f"{_rel(root, cur)} 是链接/重解析点，拒绝操作。")
        if not stat.S_ISDIR(st.st_mode):
            raise _Bad("not_directory", f"{_rel(root, cur)} 不是目录。")
    return cur


_PROJECT_BYTES = 32 * 1024 * 1024


@contextmanager
def _stage_new(root: Path, target: Path) -> Iterator[Path]:
    """连同缺失的父目录一起暂存；Windows rename 不替换已有目标。"""
    if len(target.relative_to(root).parts) > 64:
        raise _Bad("too_large", "目标目录过深。")
    if target == root or _exists(target):
        raise _Bad("already_exists", "目标已存在，不会覆盖。")
    first = target
    while first.parent != root and not _exists(first.parent):
        first = first.parent
    _need_dir(first.parent)
    with tempfile.TemporaryDirectory(dir=first.parent) as temp:
        staged = Path(temp) / "new"
        leaf = staged / target.relative_to(first)
        leaf.parent.mkdir(parents=True, exist_ok=True)
        yield leaf
        _tick()
        if _exists(first):
            raise _Bad("already_exists", "发布目标已存在。")
        staged.rename(first)


def _project_entries(parent: Path) -> Iterator[Path]:
    _need_dir(parent)
    with os.scandir(parent) as entries:
        for entry in entries:
            yield Path(entry.path)


def _project_files(directory: Path) -> dict[str, bytes]:
    """全量核验；不同于搜索，不能跳过链接、异常或超限条目。"""
    pending = [directory]
    files = {}
    count = total = 0
    while pending:
        parent = pending.pop()
        for entry in _project_entries(parent):
            _tick()
            count += 1
            if count > MAX_ITEMS:
                raise _Bad("too_large", "项目条目过多。")
            name = _rel(directory, entry)
            if len(_parts(name)) > 64:
                raise _Bad("too_large", "项目目录过深。")
            if stat.S_ISDIR(entry.lstat().st_mode):
                pending.append(entry)
                continue
            data = _read_bounded(entry)
            total += len(data)
            if total > _PROJECT_BYTES:
                raise _Bad("too_large", "项目超过 32MiB。")
            files[name] = data
    if not files:
        raise _Bad("empty_project", "项目缺少文件。")
    return files


@register(
    "create_project", "在工作区新建项目目录和源文件。\nUTF-8，不覆盖、不执行。用 read_file 和 edit_file 修改；离线应用可用 spaces 存版。",
    [Param("path", "string", "新项目目录", required=True),
     Param("files", "object", "相对文件名到正文的对象，支持子目录，单文件≤2MiB、合计≤32MiB", required=True)],
    scope=_SCOPE, danger=True,
)
@_guard
def create_project(path: str, files: dict[str, str]) -> dict[str, Any]:
    with _LOCK:
        _tick()
        if not isinstance(files, dict) or not 0 < len(files) <= MAX_RETURN:
            raise _Bad("bad_files", f"请提供 1 到 {MAX_RETURN} 个文件的对象。")
        root, target, _ = _target(path, create_root=True)
        total = 0
        expected = {}
        with _stage_new(root, target) as staged:
            staged.mkdir()
            for name, content in files.items():
                _tick()
                parts = _parts(name)
                if not parts or PureWindowsPath(name).anchor or name.endswith(("/", "\\")):
                    raise _Bad("bad_path", "必须提供相对文件名。")
                if len(parts) > 64 or len(_rel(root, target.joinpath(*parts))) > MAX_PATH:
                    raise _Bad("too_large", "文件路径过长或目录过深。")
                if not isinstance(content, str):
                    raise _Bad("bad_files", "文件正文必须是字符串。")
                if len(content) > MAX_FILE_BYTES:
                    raise _Bad("too_large", "单文件超过 2MiB。")
                try:
                    data = content.encode("utf-8")
                except UnicodeError as exc:
                    raise _Bad("bad_files", "正文不能编码为 UTF-8。") from exc
                total += len(data)
                if len(data) > MAX_FILE_BYTES or total > _PROJECT_BYTES:
                    raise _Bad("too_large", "单文件超过 2MiB 或项目超过 32MiB。")
                dest = _ensure_parents(staged, parts[:-1]) / parts[-1]
                with dest.open("xb") as out:
                    out.write(data)
                expected["/".join(parts)] = data
            if _project_files(staged) != expected:
                raise _Bad("verify_failed", "项目内容核验失败。")
        receipt = [{"path": _rel(root, target / k), "size": len(v), "sha256": _sha_bytes(v)}
                   for k, v in expected.items()]
        rel = _rel(root, target)
        return _ok(f"已创建 {rel}（{len(receipt)} 个文件，{total} 字节）。",
                   {"path": rel, "size": total, "files": receipt})


@register(
    "package_project", "打包项目源文件，供另行交付。\n在 files/ 新建 ZIP（≤2MiB），核对成员字节，返回路径和 SHA-256。",
    [Param("path", "string", "项目子目录", required=True),
     Param("name", "string", "ZIP 文件名，如 作品.zip", required=True)],
    scope=_SCOPE, danger=True,
)
@_guard
def package_project(path: str, name: str) -> dict[str, Any]:
    with _LOCK:
        _tick()
        root, source, parts = _target(path)
        if not parts or _parts(name) != (name,) or not name.lower().endswith(".zip"):
            raise _Bad("bad_path", "需要项目子目录和不含路径的 .zip 文件名。")
        _, target, _ = _target("files/" + name)
        if source in target.parents:
            raise _Bad("bad_path", "不能打包输出目录自身。")
        with _stage_new(root, target) as staged:
            files = _project_files(source)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for member, data in files.items():
                    _tick()
                    archive.writestr(member, data)
            blob = buffer.getvalue()
            if len(blob) > MAX_FILE_BYTES:
                raise _Bad("too_large", "ZIP 超过文件交付上限 2MiB，请精简后重试。")
            digest = _sha_bytes(blob)
            with staged.open("xb") as out:
                out.write(blob)
            saved = _read_bounded(staged)
            if len(saved) != len(blob) or _sha_bytes(saved) != digest:
                raise _Bad("verify_failed", "ZIP 字节数或 SHA-256 核验失败。")
            try:
                with zipfile.ZipFile(io.BytesIO(saved)) as archive:
                    if archive.namelist() != list(files):
                        raise _Bad("verify_failed", "ZIP 文件列表不符。")
                    for member, data in files.items():
                        _tick()
                        if archive.read(member) != data:
                            raise _Bad("verify_failed", "ZIP 文件内容不符。")
            except zipfile.BadZipFile as exc:
                raise _Bad("verify_failed", "ZIP 已损坏。") from exc
        rel = _rel(root, target)
        return _ok(f"已打包 {rel}，ZIP 成员字节一致（{len(files)} 个文件，{len(blob)} 字节），sha256={digest}",
                   {"path": rel, "size": len(blob), "sha256": digest, "count": len(files)})


PACKAGE_SPEC = TOOLS["package_project"]


@register(
    "write_file",
    "新建（直接建，不覆盖）或覆盖文本文件；覆盖必须给当前 sha256（先 read_file）。原子写。",
    [Param("path", "string", "相对路径（父目录不存在会安全创建）", required=True),
     Param("content", "string", "完整新内容（UTF-8，明确传空串可清空，上限 2MiB）", required=True, allow_empty=True),
     Param("expected_sha256", "string", "覆盖时必填：当前文件 sha256；新建留空")],
    scope=_SCOPE,
    danger=True,
)
@_guard
def write_file(path: str, content: str, expected_sha256: str = "") -> dict[str, Any]:
    with _LOCK:
        _tick()  # 等锁期间预算可能到期，拿到锁先确认，别排到了还动手
        if not isinstance(content, str):
            raise _Bad("bad_params", "content 必须是字符串。")
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _Bad("bad_params", "content 不是有效的 UTF-8 文本。") from exc
        if len(data) > MAX_FILE_BYTES:
            raise _Bad("too_large", f"内容 {len(data)} 字节，超过 2MiB 上限。")
        root, target, parts = _target(path, create_root=True)
        if not parts:
            raise _Bad("root_immutable", "不能写工作目录根。")
        _ensure_parents(root, parts[:-1])
        _need_dir(target.parent)
        expect = _sha_arg(expected_sha256) if str(expected_sha256 or "") else ""
        if _exists(target):
            st = _need_file(target)
            current = _sha_file(target)
            if not expect:
                raise _Bad("sha256_required",
                           f"{_rel(root, target)} 已存在（{st.st_size} 字节，sha256={current}）；"
                           "覆盖必须先 read_file 拿 sha256 再传 expected_sha256。")
            if expect != current:
                raise _Bad("sha256_mismatch",
                           f"{_rel(root, target)} 的 sha256 是 {current}，和给的不一致，未改动。")
            try:
                _, before = _read_text(target)
            except _Bad:
                before = None
            change = _change_diff(before, content, _rel(root, target))
            _tick()
            _atomic_write(target, data, exclusive=False)
            action = "覆盖"
        else:
            if expect:
                raise _Bad("sha256_mismatch", "文件不存在，expected_sha256 应为空。")
            change = _change_diff("", content, _rel(root, target))
            _tick()
            _atomic_write(target, data, exclusive=True)
            action = "新建"
        return _verified_write(target, data, {"path": _rel(root, target), "action": action, **change})


@register(
    "edit_file",
    "把文件里的一段旧字符串换成新的（默认必须唯一命中）；必须给当前 sha256。原子写。",
    [Param("path", "string", "相对路径", required=True),
     Param("old_string", "string", "要被替换的原文（非空）", required=True),
     Param("new_string", "string", "替换成什么（明确传空串删除这段）", required=True, allow_empty=True),
     Param("expected_sha256", "string", "当前文件 sha256（先 read_file）", required=True),
     Param("replace_all", "bool", "为 true 才允许替换全部命中", default=False)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def edit_file(path: str, old_string: str, new_string: str, expected_sha256: str = "",
              replace_all: bool = False) -> dict[str, Any]:
    with _LOCK:
        _tick()
        target, new_data, payload = _prepare_edit(path, old_string, new_string, expected_sha256, replace_all)
        _tick()
        _atomic_write(target, new_data, exclusive=False)
        return _verified_write(target, new_data, payload)


def _prepare_edit(path: str, old_string: str, new_string: str, expected_sha256: str,
                  replace_all: bool) -> tuple[Path, bytes, dict[str, Any]]:
    if not isinstance(old_string, str) or not old_string:
        raise _Bad("bad_params", "old_string 不能为空。")
    if not isinstance(new_string, str):
        raise _Bad("bad_params", "new_string 必须是字符串。")
    expect = _sha_arg(expected_sha256)
    root, target, parts = _target(path)
    if not parts:
        raise _Bad("root_immutable", "不能改工作目录根。")
    data, body = _read_text(target)
    current = _sha_bytes(data)
    rel = _rel(root, target)
    if current != expect:
        raise _Bad("sha256_mismatch", f"{rel} 的 sha256 是 {current}，和给的不一致，未改动。")
    count = body.count(old_string)
    if count == 0:
        raise _Bad("no_match", f"{rel} 里没有这段原文。")
    if count > 1 and not replace_all:
        raise _Bad("not_unique", f"{rel} 里这段原文出现 {count} 次；要么写得更长，要么 replace_all=True。")
    updated = body.replace(old_string, new_string) if replace_all else body.replace(old_string, new_string, 1)
    try:
        new_data = updated.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _Bad("bad_params", "新内容不是有效的 UTF-8 文本。") from exc
    if len(new_data) > MAX_FILE_BYTES:
        raise _Bad("too_large", f"改完 {len(new_data)} 字节，超过 2MiB 上限。")
    return target, new_data, {"path": rel, "sha256": _sha_bytes(new_data), "size": len(new_data),
                              "replaced": count if replace_all else 1, "before_sha256": current,
                              **_change_diff(body, updated, rel)}


@register(
    "preview_file_edit",
    "只读预览字符串替换，与 edit_file 同样校验版本和唯一命中，返回 diff，不写文件。",
    [Param("path", "string", "相对路径", required=True),
     Param("old_string", "string", "要被替换的原文（非空）", required=True),
     Param("new_string", "string", "替换内容（明确传空串删除这段）", required=True, allow_empty=True),
     Param("expected_sha256", "string", "当前文件 sha256", required=True),
     Param("replace_all", "bool", "允许替换全部命中", default=False)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def preview_file_edit(path: str, old_string: str, new_string: str, expected_sha256: str = "",
                      replace_all: bool = False) -> dict[str, Any]:
    with _LOCK:
        _tick()
        _, _, payload = _prepare_edit(path, old_string, new_string, expected_sha256, replace_all)
        payload.update(preview=True, verified=False)
        return _ok(f"只读预览：{payload['path']}；未写入；verified=false；"
                   f"替换 {payload['replaced']} 处；预期 sha256={payload['sha256']}\n" + payload["diff"], payload)


@register(
    "move_file",
    "工作目录内给文件改名/挪位置；只动普通文件，不覆盖目标，改前核 sha256。",
    [Param("source", "string", "原相对路径", required=True),
     Param("destination", "string", "新相对路径（父目录要已存在）", required=True),
     Param("expected_sha256", "string", "原文件当前 sha256", required=True)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def move_file(source: str, destination: str, expected_sha256: str) -> dict[str, Any]:
    with _LOCK:
        _tick()
        expect = _sha_arg(expected_sha256)
        root, src, src_parts = _target(source)
        if not src_parts:
            raise _Bad("root_immutable", "不能移动工作目录根。")
        st = _need_file(src)
        current = _sha_file(src)
        if current != expect:
            raise _Bad("sha256_mismatch", f"{_rel(root, src)} 的 sha256 是 {current}，和给的不一致，未移动。")
        _, dst, dst_parts = _target(destination)
        if not dst_parts:
            raise _Bad("root_immutable", "不能移动到工作目录根。")
        _need_dir(dst.parent)
        if _exists(dst):
            raise _Bad("exists", f"目标已存在：{_rel(root, dst)}；不覆盖。")
        _tick()
        os.rename(src, dst)
        rel_src, rel_dst = _rel(root, src), _rel(root, dst)
        return _ok(f"移动成功：{rel_src} → {rel_dst}；{st.st_size} 字节；sha256={current}",
                   {"source": rel_src, "destination": rel_dst, "sha256": current, "size": st.st_size})


@register(
    "trash_file",
    "把单个文件丢进工作目录内的回收站（可 restore_file 还原）；核 sha256，不永久删。",
    [Param("path", "string", "要丢的相对路径", required=True),
     Param("expected_sha256", "string", "当前 sha256", required=True)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def trash_file(path: str, expected_sha256: str) -> dict[str, Any]:
    with _LOCK:
        _tick()
        expect = _sha_arg(expected_sha256)
        root, src, parts = _target(path)
        if not parts:
            raise _Bad("root_immutable", "不能回收工作目录根。")
        st = _need_file(src)
        current = _sha_file(src)
        rel = _rel(root, src)
        if current != expect:
            raise _Bad("sha256_mismatch", f"{rel} 的 sha256 是 {current}，和给的不一致，未移动。")
        trash_root = root / TRASH_NAME
        try:
            trash_root.mkdir(exist_ok=True)
            trash_st = os.lstat(trash_root)
        except OSError as exc:
            raise _Bad("io_error", f"回收站不可用（{exc.__class__.__name__}）。") from exc
        if _is_reparse(trash_st) or not stat.S_ISDIR(trash_st.st_mode):
            raise _Bad("reparse", "回收站目录异常，拒绝使用。")
        tid = uuid.uuid4().hex
        slot = trash_root / tid
        slot.mkdir()
        payload = slot / "payload"
        try:
            _tick()
            os.rename(src, payload)
        except OSError as exc:
            try:
                slot.rmdir()
            except OSError:
                pass
            raise _Bad("io_error", f"移动进回收站失败（{exc.__class__.__name__}），原文件未动。") from exc
        meta = {"version": 1, "trash_id": tid, "original_path": rel,
                "sha256": current, "size": st.st_size}
        try:
            _atomic_write(slot / "metadata.json",
                          json.dumps(meta, ensure_ascii=False).encode("utf-8"), exclusive=True)
        except (_Bad, OSError):
            try:
                os.rename(payload, src)
            except OSError:
                return {"ok": False, "status": "unknown", "error_code": "trash_uncertain",
                        "payload": {"trash_id": tid},
                        "text": f"元数据写入失败，且自动放回 {rel} 也失败了；文件在 {TRASH_NAME}/{tid}/payload，"
                                "状态不确定，别重试，需人工核实。"}
            return _fail("io_error", f"元数据写入失败，已把 {rel} 放回原处，未改动内容。")
        return _ok(f"已移入回收站：{rel}；trash_id={tid}；{st.st_size} 字节；sha256={current}；"
                   f"要还原用 restore_file(trash_id=\"{tid}\")。",
                   {"trash_id": tid, "path": rel, "sha256": current, "size": st.st_size})


@register(
    "restore_file",
    "按 trash_id 把文件从回收站放回原路径；核 payload 哈希，不覆盖现存文件。",
    [Param("trash_id", "string", "回收站编号（trash_file 返回的）", required=True)],
    scope=_SCOPE,
    danger=True,
)
@_guard
def restore_file(trash_id: str) -> dict[str, Any]:
    with _LOCK:
        _tick()
        tid = _trash_id(trash_id)
        # 逐组件验，含 .zb-trash 本身；只查末级会漏父目录被换成链接的情况。
        root, slot, _ = _target(f"{TRASH_NAME}/{tid}", allow_trash=True)
        _need_dir(slot)
        meta_file = slot / "metadata.json"
        st = _need_file(meta_file)
        if st.st_size > MAX_META:
            raise _Bad("trash_invalid", "回收站元数据异常，拒绝还原。")
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            raise _Bad("trash_invalid", "回收站元数据读不出来，拒绝还原。") from None
        if not isinstance(meta, dict) or meta.get("version") != 1:
            raise _Bad("trash_invalid", "回收站元数据版本不认识，拒绝还原。")
        if meta.get("trash_id") != tid:
            raise _Bad("trash_invalid", "回收站元数据和编号对不上，拒绝还原。")
        if meta.get("restored") is True:
            raise _Bad("trash_invalid", "这条回收记录已经还原过了。")
        # 元数据不可信：原路径按同一套规则重新验一遍（越界/链接/保留区都会被拦）。
        original = meta.get("original_path")
        if not isinstance(original, str):
            raise _Bad("trash_invalid", "回收站元数据里的原路径无效，拒绝还原。")
        _, dest, parts = _target(original)
        if not parts:
            raise _Bad("trash_invalid", "元数据指向工作目录根，拒绝还原。")
        expect = meta.get("sha256")
        size = meta.get("size")
        if not isinstance(expect, str) or not isinstance(size, int):
            raise _Bad("trash_invalid", "回收站元数据里的哈希/大小无效，拒绝还原。")
        payload = slot / "payload"
        payload_st = _need_file(payload)
        current = _sha_file(payload)
        if current != _sha_arg(expect) or payload_st.st_size != size:
            raise _Bad("sha256_mismatch", "回收站里的 payload 和记录对不上（可能被改过），拒绝还原。")
        _need_dir(dest.parent)
        if _exists(dest):
            raise _Bad("exists", f"原路径已有文件：{_rel(root, dest)}；不覆盖，先自己处理。")
        _tick()
        os.rename(payload, dest)
        rel = _rel(root, dest)
        meta.update({"restored": True, "restored_to": rel})
        try:
            _atomic_write(meta_file, json.dumps(meta, ensure_ascii=False).encode("utf-8"), exclusive=False)
        except (_Bad, OSError):
            return {"ok": False, "status": "unknown", "error_code": "restore_uncertain",
                    "text": f"文件已放回 {rel}，但回收站记录标记失败；文件本身没问题，别重复还原。"}
        return _ok(f"还原成功：{rel}；{size} 字节；sha256={current}；回收记录已标记为已还原。",
                   {"path": rel, "sha256": current, "size": size, "trash_id": tid})


__all__ = ["WORKSPACE_ROOT", "WORKSPACE_TOOLS"]

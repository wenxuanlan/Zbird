"""Current-user DPAPI proxy credentials; the only decryptor and launcher."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

NAMES = ("OPENCODE_API_KEY", "OPENCODE_SESSION_ID")
ERROR = "模型代理凭据不可读取；请在设置页替换或明确清除，未回退环境变量"


class CredentialError(ValueError):
    pass


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _crypt(raw: bytes, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise CredentialError("模型代理加密存储仅支持 Windows 当前用户")
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise CredentialError(ERROR)
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel.LocalFree(target.data)


def legacy_credential_path() -> Path:
    if os.name != "nt":
        raise CredentialError("模型代理加密存储仅支持 Windows 当前用户")
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 28, None, 0, buf):
        raise CredentialError(ERROR)
    return Path(buf.value) / "Zhuniao" / "Secrets" / "proxy.dpapi"


def credential_path() -> Path:
    # Existing legacy ciphertext remains authoritative, even when damaged.
    legacy = legacy_credential_path()
    try:
        legacy.lstat()
    except FileNotFoundError:
        return Path(__file__).resolve().parents[3] / "data" / "run" / "proxy.dpapi"
    return legacy


def _safe_path(path: Path | None = None) -> Path:
    path = credential_path() if path is None else path
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise CredentialError(ERROR)
        if part == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise CredentialError(ERROR)
    return path


def _validate(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != set(NAMES):
        raise CredentialError("请同时填写 API key 和 session ID")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 8192
           or any(ord(c) < 32 or ord(c) == 127 for c in v) for v in value.values()):
        raise CredentialError("凭据不能为空、超过 8192 字符或包含控制字符")
    return value


def load_environment() -> dict[str, str]:
    """Saved pair overrides inherited pair; damaged saved data never falls back."""
    env = dict(os.environ)
    try:
        path = _safe_path()
        if path.exists():
            if path.stat().st_size > 65536:
                raise CredentialError(ERROR)
            env.update(_validate(json.loads(_crypt(path.read_bytes(), True))))
    except Exception:
        raise CredentialError(ERROR) from None
    if any(not env.get(name, "").strip() for name in NAMES):
        raise CredentialError("代理未配置：请在设置页保存凭据，或提供 OPENCODE_API_KEY / OPENCODE_SESSION_ID 环境变量")
    _validate({name: env[name] for name in NAMES})
    return env


def status() -> dict[str, bool]:
    try:
        _validate({name: os.environ.get(name, "") for name in NAMES})
        environment = True
    except CredentialError:
        environment = False
    try:
        saved = _safe_path().exists()
        if saved:
            load_environment()
        return dict(saved=saved, available=saved or environment, invalid=False, environment=environment)
    except Exception:
        return dict(saved=True, available=False, invalid=True, environment=environment)


def save(api_key: str, session_id: str) -> None:
    value = _validate(dict(zip(NAMES, (api_key, session_id))))
    encrypted = _crypt(json.dumps(value).encode("utf-8"))
    temporary = None
    try:
        path = _safe_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _safe_path()
        fd, temporary = tempfile.mkstemp(prefix=".proxy-", dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        raise CredentialError("代理凭据保存失败；原配置未确认改变") from None
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)


def clear() -> None:
    try:
        _safe_path().unlink(missing_ok=True)
    except Exception:
        raise CredentialError("代理凭据清除失败") from None


def launch() -> int:
    root = Path(__file__).resolve().parents[3]
    env = load_environment()
    # No child output: an upstream exception must never put credentials in a log.
    with subprocess.Popen(["node", str(root / "tools" / "opencode-go-proxy.cjs"), "8890"],
                          cwd=root / "tools", env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        return child.wait()


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["check"]:
            load_environment()
        elif not sys.argv[1:]:
            sys.exit(launch())
        else:
            raise CredentialError("无效启动选项")
    except Exception:
        print("代理未启动：凭据缺失、加密损坏或启动失败；请检查设置页", file=sys.stderr)
        sys.exit(1)

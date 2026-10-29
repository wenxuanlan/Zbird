"""Local, current-user DPAPI management token. No HTTP bootstrap or rotation."""
from __future__ import annotations

import getpass
import os
from pathlib import Path
import sys
import tempfile
import warnings

from .proxy_credentials import CredentialError, _crypt, _safe_path

ERROR = "管理令牌密文不可读取；拒绝匿名启动，请在本机检查配置"


def token_path() -> Path:
    from .paths import get_paths
    return get_paths().data_dir / "run" / "web-token.dpapi"


def validate(token: str) -> str:
    if not isinstance(token, str) or not 32 <= len(token) <= 8192 or not token.isascii() or not token.isalnum():
        raise ValueError("管理令牌须为 32–8192 位 ASCII 字母数字，请用密码管理器生成随机值")
    return token


def load(path: Path | None = None) -> str:
    if path is None and os.name != "nt":
        return ""
    try:
        path = _safe_path(token_path() if path is None else path)
        if not path.exists():
            return ""
        if path.stat().st_size > 65536:
            raise ValueError(ERROR)
        return validate(_crypt(path.read_bytes(), True).decode("ascii"))
    except Exception:
        raise ValueError(ERROR) from None


def local_token(path: Path) -> str:
    """Single-user local sidecar: exclusive creation, bounded partial-write retry."""
    import secrets
    import time
    try:
        path = _safe_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _safe_path(path)
        try:
            with path.open("x", encoding="ascii") as stream:
                stream.write(secrets.token_hex(32))
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass
        for attempt in range(100):
            _safe_path(path)
            if path.stat().st_size == 64:
                return validate(path.read_text(encoding="ascii"))
            if path.stat().st_size > 64 or attempt == 99:
                raise ValueError(ERROR)
            time.sleep(0.02)
        raise ValueError(ERROR)
    except Exception:
        raise ValueError(ERROR) from None


def automatic() -> str:
    # Never replace a damaged or unreadable local token with a new identity.
    from .paths import get_paths
    return load() or local_token(get_paths().data_dir / "run" / "web-token")


def initialize(token: str, *, path: Path | None = None, config_reader=None) -> None:
    """Create only; lock serializes initializers, Windows rename refuses overwrite."""
    validate(token)
    if os.name != "nt":
        raise ValueError("管理令牌加密初始化仅支持 Windows 当前用户")
    if config_reader is None:
        from .config import load_config
        config_reader = load_config
    temporary = None
    locked = False
    lock = None
    try:
        path = _safe_path(token_path() if path is None else path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _safe_path(path)
        lock = _safe_path(path.with_suffix(".init-lock"))
        with lock.open("xb"):
            locked = True
            if _safe_path(path).exists() or config_reader().get("webapi_token"):
                raise ValueError("已配置管理令牌，初始化拒绝覆盖")
            encrypted = _crypt(token.encode("ascii"))
            fd, name = tempfile.mkstemp(prefix=".web-token-", dir=path.parent)
            temporary = Path(name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            _safe_path(path)
            # Windows rename is atomic and fails if destination already exists.
            temporary.rename(path)
            temporary = None
    except FileExistsError:
        raise ValueError("管理令牌已存在或初始化正在进行，拒绝覆盖；异常退出遗留锁需本机核查") from None
    except CredentialError:
        raise ValueError("管理令牌路径不安全或加密失败") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        if locked and lock is not None:
            lock.unlink(missing_ok=True)


def main() -> int:
    print("桌面软件已自动管理本机授权；此手工初始化入口已停用。")
    return 0

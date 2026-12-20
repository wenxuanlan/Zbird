"""Local raw-stream LoRA installation. Checks structure, not base-model compatibility."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect

from ..file_url import _linked
from ..outbound_gate import GateClosed, current_operation
from ..paths import get_paths
from .manual import current_manual_owner

# Safetensors' own header limit; weights are streamed, never loaded.
_HEADER_LIMIT = 100_000_000
_DTYPE_BITS = {"BOOL": 8, "U8": 8, "I8": 8, "I16": 16, "U16": 16, "F16": 16,
               "BF16": 16, "I32": 32, "U32": 32, "F32": 32, "F64": 64,
               "I64": 64, "U64": 64, "F8_E4M3": 8, "F8_E5M2": 8,
               "F8_E8M0": 8, "F8_E4M3FN": 8, "F8_E4M3FNUZ": 8, "F8_E5M2FNUZ": 8}


def _filename(name: str) -> None:
    if (not isinstance(name, str) or not name.endswith(".safetensors") or len(name) > 255
            or name == ".safetensors" or name.startswith(" ") or ".." in name
            or any(c in name for c in '/\\:<>"|?*')
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name)
            or name.endswith((" ", "."))
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", name.split(".")[0].rstrip(" "), re.I)):
        raise HTTPException(400, "文件名必须是安全的 .safetensors 文件名")


def _unlinked(path: Path) -> None:
    if any(_linked(p) for p in (path, *path.parents)):
        raise HTTPException(400, "安装路径含链接或重解析点，已拒绝")


def _structure(path: Path, length: int) -> None:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    with path.open("rb") as stream:
        prefix = stream.read(8)
        if len(prefix) != 8:
            raise ValueError("missing header")
        size = int.from_bytes(prefix, "little")
        if not 2 <= size <= min(_HEADER_LIMIT, length - 8):
            raise ValueError("invalid header size")
        raw = stream.read(size)
    if len(raw) != size or not raw.startswith(b"{"):
        raise ValueError("invalid header")
    header = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(header, dict):
        raise ValueError("invalid header")
    if "__metadata__" in header:
        metadata = header.pop("__metadata__")
        if not isinstance(metadata, dict) or any(not isinstance(v, str) for v in metadata.values()):
            raise ValueError("invalid metadata")
    if not header:
        raise ValueError("no tensors")
    available = length - 8 - size
    spans = []
    for tensor in header.values():
        if not isinstance(tensor, dict) or set(tensor) != {"dtype", "shape", "data_offsets"}:
            raise ValueError("invalid tensor")
        dtype, shape, offsets = tensor["dtype"], tensor["shape"], tensor["data_offsets"]
        if (not isinstance(dtype, str) or dtype not in _DTYPE_BITS
                or not isinstance(shape, list) or any(type(n) is not int or n < 0 for n in shape)
                or not isinstance(offsets, list) or len(offsets) != 2
                or any(type(n) is not int for n in offsets)):
            raise ValueError("invalid tensor fields")
        start, end = offsets
        if (not 0 <= start <= end <= available
                or math.prod(shape) * _DTYPE_BITS[dtype] != (end - start) * 8):
            raise ValueError("invalid tensor bounds")
        spans.append((start, end))
    end = 0
    for start, stop in sorted(spans):
        if start != end:
            raise ValueError("tensor gaps or overlaps")
        end = stop
    if end != available:
        raise ValueError("trailing data")


async def install(request: Request, filename: str):
    _filename(filename)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/octet-stream":
        raise HTTPException(415, "只接受 application/octet-stream 文件流")
    value = request.headers.get("content-length", "")
    if not re.fullmatch(r"[0-9]{1,20}", value) or int(value) <= 0 or request.headers.get("transfer-encoding"):
        raise HTTPException(400, "需要合法 Content-Length，且不接受分块传输编码")
    length = int(value)
    token = current_operation()
    owner = current_manual_owner()

    def check():
        if token is None or owner.snapshot()["closing"]:
            raise GateClosed("installation stopping")
        token.gate.check(token)

    temporary = None
    try:
        check()
        directory = get_paths().root / "tools" / "ComfyUI" / "models" / "loras"
        target = directory / filename
        _unlinked(target)
        directory.mkdir(parents=True, exist_ok=True)
        _unlinked(target)
        if target.exists():
            raise HTTPException(409, "同名文件已存在，不会覆盖")
        if shutil.disk_usage(directory).free < length:
            raise HTTPException(507, "磁盘可用空间不足")
        total = 0
        with tempfile.NamedTemporaryFile(prefix=".zb-lora-", suffix=".tmp", dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            async for chunk in request.stream():
                check()
                _unlinked(temporary)
                total += len(chunk)
                if total > length:
                    raise HTTPException(400, "上传字节数与 Content-Length 不符")
                if chunk:
                    if shutil.disk_usage(directory).free < len(chunk):
                        raise HTTPException(507, "磁盘可用空间不足")
                    stream.write(chunk)
            if total != length:
                raise HTTPException(400, "上传字节数与 Content-Length 不符")
            stream.flush()
            os.fsync(stream.fileno())
        check()
        _structure(temporary, total)
        _unlinked(target)
        check()
        # No await between final admission check and no-overwrite publication.
        if os.name == "nt":
            os.rename(temporary, target)
        else:
            os.link(temporary, target)
        return {"ok": True, "file": "loras/" + filename}
    except HTTPException:
        raise
    except FileExistsError:
        raise HTTPException(409, "同名文件已存在，不会覆盖") from None
    except GateClosed:
        raise HTTPException(503, "服务正在停止，安装未发布") from None
    except ClientDisconnect:
        raise HTTPException(400, "上传已中断，安装未发布") from None
    except (ValueError, UnicodeError, OverflowError, RecursionError):
        raise HTTPException(400, "safetensors 结构无效或文件已截断，安装未发布") from None
    except Exception:
        raise HTTPException(400, "文件上传或安装失败，安装未确认") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

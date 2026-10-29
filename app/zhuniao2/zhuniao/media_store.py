"""Content-addressed new media writes; no application imports or initialization."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import re
import stat
import tempfile


def _verify_existing(path: Path, digest: str) -> None:
    """Never accept a directory, symlink/reparse point, or corrupt object."""
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & 0x400):
        raise OSError(f"Unsafe media target: {path}")
    h = hashlib.sha256()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError(f"Media target changed during verification: {path}")
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != digest:
        raise OSError(f"Corrupt content-addressed media target: {path}")


def store_media(src: Path, dst_dir: Path) -> Path:
    """Copy actual bytes to a closed, synced staging file, then link without overwrite.

    A filesystem without hard-link support fails explicitly; no overwrite fallback.
    Safe suffixes are lowercase ASCII alphanumerics (1..16); others are omitted.
    The source is never renamed/deleted, including when already inside dst_dir.
    A successful link is the commit point. Staging cleanup is best effort and must
    not turn an already committed write into a reported failure. This guarantees
    atomic visibility, not directory-entry durability across sudden power loss.
    """
    src, dst_dir = Path(src), Path(dst_dir)
    suffix = src.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,16}", suffix):
        suffix = ""
    dst_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=".media-", suffix=".tmp",
                                         dir=dst_dir, delete=False) as output:
            temporary = Path(output.name)
            digest = hashlib.sha256()
            with src.open("rb") as source:
                for chunk in iter(lambda: source.read(1 << 20), b""):
                    if output.write(chunk) != len(chunk):
                        raise OSError("Short media staging write")
                    digest.update(chunk)
            output.flush()
            os.fsync(output.fileno())
        hexdigest = digest.hexdigest()
        target = dst_dir / f"{hexdigest}{suffix}"
        try:
            os.link(temporary, target)
        except FileExistsError:
            _verify_existing(target, hexdigest)
        return target
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                # Never mask the original error or report an already committed
                # publication as failed. A leftover .tmp is not a library object.
                try:
                    logging.getLogger(__name__).warning("Media staging cleanup failed: %s", temporary,
                                                        exc_info=True)
                except Exception:
                    # A user-installed logging handler must not change commit state.
                    pass

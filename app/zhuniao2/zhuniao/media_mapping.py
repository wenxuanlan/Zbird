"""Explicit offline copies + legacy-path mapping; never changes source files or DB.

Run this FILE directly (not ``-m zhuniao...``, which initializes the package):
    python media_mapping.py --output NEW_DIRECTORY --copy SOURCE [SOURCE ...]
Only explicitly listed files are read. No default paths, scanning, DB, or activation.
The output must not exist; failed exports may leave objects but no valid manifest.
Use a new output directory to retry. Production use needs separate authorization.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import tempfile

if __package__:
    from .media_store import store_media
else:
    from media_store import store_media


def export_media_mapping(sources: list[Path], output: Path) -> Path:
    """Copy selected regular files and atomically publish manifest.json, no overwrite.

    Paths refer to trusted, offline directories: concurrent hostile directory/link
    swaps are not supported. Hashes describe the copied bytes, not a source snapshot.
    Old application references remain valid because neither files nor rows are moved.
    The manifest is an audit map, not authorization to rewrite database references.
    """
    if not sources:
        raise ValueError("At least one explicit source is required")
    selected = []
    for source in sources:
        source = Path(os.path.abspath(source))
        info = source.lstat()
        if (not stat.S_ISREG(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError(f"Not a regular source file: {source}")
        selected.append(source)
    output = Path(os.path.abspath(output))
    output.mkdir()  # Exclusive reservation; never reuse an existing bundle.
    entries = []
    for source in selected:
        target = store_media(source, output / "objects")
        entries.append({"source": str(source), "target": target.relative_to(output).as_posix(),
                        "sha256": target.name[:64]})
    manifest = output / "manifest.json"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output,
                                         prefix=".mapping-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"version": 1, "mode": "offline-copy-only", "entries": entries},
                      stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, manifest)  # Atomic, no overwrite, same contract as store_media.
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass  # A cleanup failure must not negate a committed manifest.
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New offline output directory")
    parser.add_argument("--copy", required=True, nargs="+", type=Path,
                        help="Explicit source files to copy, without modifying originals")
    args = parser.parse_args()
    print(export_media_mapping(args.copy, args.output))


if __name__ == "__main__":
    main()

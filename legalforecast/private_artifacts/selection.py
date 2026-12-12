"""Collect exactly the selected files into a private inner ZIP."""

from __future__ import annotations

import io
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from legalforecast.immutable_io import read_single_link_file


def pack(selection: str) -> bytes | None:
    """Preserve the upload root for one directory, explicit files or *.zip."""
    paths = [Path(line.strip()) for line in selection.splitlines() if line.strip()]
    if not paths or any(not p.is_absolute() or ".." in p.parts for p in paths):
        raise ValueError("expected absolute artifact input paths")
    root = Path(os.path.commonpath([p.parent for p in paths]))
    if len(paths) == 1 and paths[0].is_dir():
        root = paths[0]
    if len(paths) == 1 and paths[0].name == "*.zip":
        paths = sorted(root.glob("*.zip"))
    selected: set[Path] = set()
    for path in paths:
        if path.is_symlink() or any(c in str(path) for c in "*?["):
            raise ValueError("invalid artifact selection")
        if not path.exists():
            continue
        if path.is_dir():
            for item in path.rglob("*"):
                if item.is_symlink():
                    raise ValueError("linked artifact entry")
                if not item.is_dir():
                    selected.add(item)
        else:
            selected.add(path)
    if not selected:
        return None
    output = io.BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
        for member in sorted(selected):
            archive.writestr(
                member.relative_to(root).as_posix(),
                read_single_link_file(member, label="private transfer"),
            )
    return output.getvalue()

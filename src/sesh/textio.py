"""Opening transcripts that may hold bytes that are not valid UTF-8.

One such byte (a crash mid-write, a bad disk block) must cost at most its own
line, not the file or, through an uncaught error, every session of a provider.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import IO

_NOT_FROM_BYTES = re.compile("[\ud800-\udc7f\udd00-\udfff]")
_FROM_BYTES = re.compile("[\udc80-\udcff]")


def open_text(path: str | Path) -> IO[str]:
    """Open a file to show or index it. Never write back what this returns."""
    return open(path, encoding="utf-8", errors="replace")


def open_exact(path: str | Path) -> IO[str]:
    """Open a file that is about to be rewritten, keeping every byte."""
    return open(path, encoding="utf-8", errors="surrogateescape", newline="")


def replace_file(path: Path, lines: list[str], suffix: str) -> None:
    """Atomically write back lines that came from :func:`open_exact`."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.writelines(lines)
        os.replace(tmp, str(path))
    except BaseException:
        os.unlink(tmp)
        raise


def dump_line(entry: object, original: str) -> str:
    """JSON for a changed record, keeping undecodable bytes of its old line."""
    if not _FROM_BYTES.search(original):
        return json.dumps(entry) + "\n"
    text = json.dumps(entry, ensure_ascii=False)
    return _NOT_FROM_BYTES.sub(lambda m: f"\\u{ord(m.group()):04x}", text) + "\n"

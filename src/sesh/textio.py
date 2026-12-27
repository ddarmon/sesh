"""Opening transcripts that may hold bytes that are not valid UTF-8.

One such byte (a crash mid-write, a bad disk block) must cost at most its own
line, not the file or, through an uncaught error, every session of a provider.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Callable
from functools import wraps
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
    """JSON for a changed record, keeping undecodable bytes of its old line.

    Every rewrite of a record read with :func:`open_exact` must use this:
    ``json.dumps`` would turn a bad byte into a ``\\udcXX`` escape, which later
    cannot be printed. (A record holding both a bad byte and a literal escape in
    that same range is ambiguous, and the escape becomes a byte.)
    """
    if not _FROM_BYTES.search(original):
        return json.dumps(entry) + "\n"
    text = json.dumps(entry, ensure_ascii=False)
    return _NOT_FROM_BYTES.sub(lambda m: f"\\u{ord(m.group()):04x}", text) + "\n"


_MUST_BE_TEXT = ("id", "cwd", "summary", "project_path")


def skips_damaged_file(parse: Callable) -> Callable:
    """For a function that indexes one file: a failure costs only that file.

    Providers index all their files in one go, so an uncaught error over an
    unexpected record would hide every other session too.
    """
    @wraps(parse)
    def guarded(*args, **kwargs):
        try:
            result = parse(*args, **kwargs)
            fields = result if isinstance(result, dict) else getattr(result, "__dict__", {})
            for name in _MUST_BE_TEXT:
                if not isinstance(fields.get(name) or "", str):
                    raise TypeError(f"{name} is not text")
            return result
        except Exception as exc:
            path = next((a for a in args if isinstance(a, Path)), None)
            print(f"sesh: skipped {path}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return None

    return guarded

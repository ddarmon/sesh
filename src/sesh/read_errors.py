"""Lets a caller learn that a provider could not read part of a session.

Message loaders skip a file they cannot read, so that the TUI and single
commands show what they can. That makes "unreadable" look like "empty", which a
program reading many sessions must be able to tell apart. A loader calls
:func:`note` where it skips something, and it is dropped unless a caller is
inside :func:`collect`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_heard: ContextVar[list[str] | None] = ContextVar("sesh_read_errors", default=None)


def describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def note(problem: Exception | str) -> None:
    """Report something a loader could not read and is about to skip."""
    heard = _heard.get()
    if heard is not None:
        heard.append(problem if isinstance(problem, str) else describe(problem))


@contextmanager
def collect() -> Iterator[list[str]]:
    """Gather what loaders skip inside this block."""
    heard: list[str] = []
    token = _heard.set(heard)
    try:
        yield heard
    finally:
        _heard.reset(token)

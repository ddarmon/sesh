"""Remove a deleted session from Codex's own SQLite databases.

Current Codex keeps a copy of each conversation in ``~/.codex/*.sqlite``, so
unlinking the rollout is not a delete. ``codex delete --force <id>`` clears
the copy, and the schema is Codex's to change, so the work is left to it.
sesh only looks for what is left, and clears the one table that command
misses (0.180.0): ``turn_metadata_*.sqlite``, which holds bits of message text.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path

DELETE_TIMEOUT = 60  # seconds, per ``codex delete``
BUSY_TIMEOUT = 5  # seconds to wait for a running Codex to release a database

# (database, table, column holding the session id), for the check afterward.
_COPIES = (
    ("state", "threads", "id"),
    ("thread_history", "thread_items", "thread_id"),
    ("logs", "logs", "thread_id"),
)


class CodexStoreError(RuntimeError):
    """A session could not be fully removed from Codex's databases."""


def _open(path: Path) -> sqlite3.Connection:
    # Read-write even for lookups: a WAL database whose ``-shm`` file is gone
    # cannot be opened read-only.
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=BUSY_TIMEOUT)


def _databases(home: Path, name: str) -> Iterator[Path]:
    # The number is a schema generation; an upgrade can leave an older file.
    yield from sorted(home.glob(f"{name}_*.sqlite"))


def _has_columns(conn: sqlite3.Connection, table: str, *columns: str) -> bool:
    found = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    return found.issuperset(columns)


def stored_ids(home: Path, ids: Iterable[str]) -> tuple[set[str], bool]:
    """Which of these session ids Codex's databases still hold, and whether
    that can be told: False when a database has a layout sesh does not know."""
    ids = list(ids)
    held: set[str] = set()
    known = True
    for name, table, column in _COPIES:
        for path in _databases(home, name):
            try:
                conn = _open(path)
                try:
                    if not _has_columns(conn, table, column):
                        known = False
                        continue
                    for sid in ids:
                        if sid not in held and conn.execute(
                            f'SELECT 1 FROM "{table}" WHERE "{column}" = ? LIMIT 1', (sid,)
                        ).fetchone():
                            held.add(sid)
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                raise CodexStoreError(f"could not read {path}: {exc}") from exc
    return held, known


def _clear_turn_metadata(home: Path, ids: list[str]) -> None:
    for path in _databases(home, "turn_metadata"):
        try:
            conn = _open(path)
            try:
                if not (_has_columns(conn, "turns", "id", "rollout")
                        and _has_columns(conn, "facts", "turn")):
                    continue
                with conn:
                    for sid in ids:
                        conn.execute(
                            "DELETE FROM facts WHERE turn IN "
                            "(SELECT id FROM turns WHERE rollout = ?)", (sid,)
                        )
                        conn.execute("DELETE FROM turns WHERE rollout = ?", (sid,))
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise CodexStoreError(f"could not clear {path}: {exc}") from exc


def _codex_delete(codex: str, home: Path, sid: str) -> str:
    """Run Codex's own delete; returns what it said if it failed."""
    try:
        result = subprocess.run(
            [codex, "delete", "--force", sid],
            env={**os.environ, "CODEX_HOME": str(home)},
            cwd=home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=DELETE_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if result.returncode == 0:
        return ""
    lines = (result.stderr or result.stdout).strip().splitlines()
    return lines[-1] if lines else f"exit status {result.returncode}"


def delete_from_databases(home: Path, ids: Iterable[str]) -> None:
    """Remove sessions from Codex's databases, or raise ``CodexStoreError``.

    Does nothing when no database holds them (older Codex, or none). Codex
    also removes the rollout and the title entry. Success is judged by what
    the databases hold afterward, not by the exit status: deleting a root
    also deletes its spawned sub-agents, whose own delete then fails. Only
    when a database's layout is unknown does the exit status decide.
    """
    ids = list(ids)
    held, known = stored_ids(home, ids)
    if held or not known:
        codex = shutil.which("codex")
        if codex is None:
            raise CodexStoreError(
                "Codex's databases hold a copy of this session, and removing it "
                "needs the `codex` command, which is not on PATH. Nothing was deleted."
            )
        problems = [
            problem for sid in ids if sid in held or not known
            if (problem := _codex_delete(codex, home, sid))
        ]
        left, known = stored_ids(home, ids)
        if not left and not known and problems:
            raise CodexStoreError(f"`codex delete` failed: {'; '.join(problems)}")
        if left:
            raise CodexStoreError(
                f"Codex's databases still hold {', '.join(sorted(left))} after "
                f"`codex delete` ({'; '.join(problems) or 'it reported success'})."
            )
    _clear_turn_metadata(home, ids)

"""Remove a session from Codex's SQLite databases as well as its rollouts.

Current Codex keeps a copy of each conversation in ``~/.codex/*.sqlite``, so
unlinking the rollout is not a delete. ``codex delete --force <id>`` clears
the copy, and the schema is Codex's to change, so the work is left to it.
sesh adds what that command (0.180.0) does not give:

- It unlinks the rollout *before* it clears the databases, so a failure would
  leave text behind for a session sesh no longer lists. The rollouts are set
  aside first and put back unless everything succeeded.
- It leaves ``turn_metadata_*.sqlite``, which holds bits of message text, and
  the databases of an earlier schema generation.
- Its exit status is not proof. The databases are read again afterward.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

DELETE_TIMEOUT = 60  # seconds, per ``codex delete``
UNLOAD_DELAY = 60  # seconds, Codex's default `thread_unload_delay_secs`
BUSY_TIMEOUT = 5  # seconds to wait for a running Codex to release a database
ASIDE_PREFIX = "sesh-delete-"

# (database, table, column holding the session id): what must be empty afterward.
_COPIES = (
    ("state", "threads", "id"),
    ("thread_history", "thread_items", "thread_id"),
    ("logs", "logs", "thread_id"),
)


class CodexStoreError(RuntimeError):
    """A session could not be fully removed. Its rollouts are in place."""


class CodexSessionLoaded(CodexStoreError):
    """Codex holds the session, or a sub-agent of it. Nothing was touched.

    That does not mean it is on screen. The Codex TUI is a client of a shared
    ``codex app-server``, which keeps a session loaded until it has been idle
    for ``UNLOAD_DELAY`` seconds after its last client left.
    """

    def __init__(self, message: str, home: Path, ids: list[str]) -> None:
        super().__init__(message)
        self._home = home
        self._ids = ids

    def still_loaded(self) -> bool:
        return bool(_open_elsewhere(self._home, self._ids))


# -- databases ---------------------------------------------------------------


@contextmanager
def _database(path: Path) -> Iterator[sqlite3.Connection]:
    # Read-write even for lookups: a WAL database whose ``-shm`` file is gone
    # cannot be opened read-only.
    try:
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=BUSY_TIMEOUT
        )
        try:
            yield conn
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise CodexStoreError(f"{path}: {exc}") from exc


def _database_dirs(home: Path) -> list[Path]:
    """Where the databases can be: Codex lets a setting move them."""
    dirs = [home]
    if moved := os.environ.get("CODEX_SQLITE_HOME"):
        dirs.append(Path(moved).expanduser())
    try:
        import tomllib

        with open(home / "config.toml", "rb") as f:
            moved = tomllib.load(f).get("sqlite_home")
        if isinstance(moved, str) and moved:
            dirs.append(home / Path(moved).expanduser())
    except (ImportError, OSError, ValueError):  # tomllib is Python 3.11+
        pass
    return list(dict.fromkeys(d.resolve() for d in dirs))


def _generations(home: Path, name: str) -> Iterator[list[Path]]:
    """Per folder, the ``{name}_N.sqlite`` files, newest first. N is a schema
    generation; Codex uses the highest and may leave older ones behind."""
    for folder in _database_dirs(home):
        numbered = [
            (int(m.group(1)), path)
            for path in folder.glob(f"{name}_*.sqlite")
            if (m := re.fullmatch(rf"{name}_(\d+)\.sqlite", path.name))
        ]
        if numbered:
            yield [path for _, path in sorted(numbered, reverse=True)]


def _has_columns(conn: sqlite3.Connection, table: str, *columns: str) -> bool:
    found = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    return found.issuperset(columns)


def stored_ids(
    home: Path, ids: Iterable[str], current_only: bool = False
) -> tuple[dict[str, Path], bool]:
    """Which of these session ids Codex's databases still hold (with one that
    does), and whether that can be told: False when a current database has a
    layout sesh does not know."""
    ids = list(ids)
    held: dict[str, Path] = {}
    known = True
    for name, table, column in _COPIES:
        for paths in _generations(home, name):
            for path in paths[:1] if current_only else paths:
                with _database(path) as conn:
                    if not _has_columns(conn, table, column):
                        known = known and path != paths[0]
                        continue
                    held.update(
                        (sid, path) for sid in ids if conn.execute(
                            f'SELECT 1 FROM "{table}" WHERE "{column}" = ? LIMIT 1', (sid,)
                        ).fetchone()
                    )
    return held, known


def _spawned(home: Path, ids: Iterable[str]) -> set[str]:
    """Sub-agents the databases record under these sessions, at any depth."""
    seen, todo = set(ids), list(ids)
    for paths in _generations(home, "state"):
        with _database(paths[0]) as conn:
            if not _has_columns(conn, "thread_spawn_edges", "parent_thread_id", "child_thread_id"):
                continue
            queue = list(todo)
            while queue:
                for (child,) in conn.execute(
                    "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id = ?",
                    (queue.pop(),),
                ).fetchall():
                    if child not in seen:
                        seen.add(child)
                        queue.append(child)
    return seen - set(todo)


def _clear_leftovers(home: Path, ids: list[str]) -> None:
    """Delete the rows ``codex delete`` leaves: turn metadata, and the copies
    in databases of an earlier generation, which Codex no longer reads."""
    for paths in _generations(home, "turn_metadata"):
        for path in paths:
            with _database(path) as conn:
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
    for name, table, column in _COPIES:
        for paths in _generations(home, name):
            for path in paths[1:]:
                with _database(path) as conn:
                    if _has_columns(conn, table, column):
                        with conn:
                            conn.executemany(
                                f'DELETE FROM "{table}" WHERE "{column}" = ?', [(s,) for s in ids]
                            )


# -- rollouts ----------------------------------------------------------------


# Codex can compress rollouts in place, ``X.jsonl`` to ``X.jsonl.zst``. Whether it
# does depends on the settings and clients in use. As of 0.180.0 (December 2026):
#
# - A pass covers ``sessions/`` and ``archived_sessions/``, and none starts
#   within 6 hours of the start of one that finished. It takes only rollouts
#   that have gone 7 days without a change, and skips one whose header it
#   cannot read or whose thread is in use.
# - It runs when Codex starts if ``features.local_thread_store_compression`` is
#   on (it is off by default), or when a client calls ``rollout/compress``. The
#   desktop app does that on connecting, unless the setting is false or the
#   app's own default for it is off. The CLI never makes that call, but it
#   shares ``sessions/`` with the app, so its rollouts can be compressed too.
# - Appending to a compressed rollout first turns it back into ``X.jsonl``.
#
# https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/rollout/src/compression.rs#L387-L388
# https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/app-server/README.md#local-rollout-compression
# (The desktop app's part is read from its bundle, 26.1218.51550.)


def rollout_stem(rollout: Path) -> str:
    """The file's name without ``.jsonl`` or ``.jsonl.zst``."""
    return rollout.name.removesuffix(".zst").removesuffix(".jsonl")


def current_copy(rollout: Path) -> Path:
    """This rollout under the name it has now, if Codex has compressed or
    expanded it since the path was recorded."""
    if not rollout.exists():
        if rollout.name.endswith(".jsonl.zst"):
            other = rollout.with_suffix("")
        elif rollout.suffix == ".jsonl":
            other = rollout.with_name(rollout.name + ".zst")
        else:
            return rollout
        if other.exists():
            return other
    return rollout


def is_spare_copy(rollout: Path) -> bool:
    """Whether this is a compressed rollout with the plain file beside it.

    The plain one is the one to read. Codex appends only to that, and a backup
    made before the compression can hold records Codex has since dropped.
    """
    return rollout.name.endswith(".jsonl.zst") and rollout.with_suffix("").exists()


def every_rollout_file(sessions: Path) -> Iterator[Path]:
    """All rollouts, plain and compressed, both files of a pair included."""
    yield from sessions.rglob("*.jsonl")
    yield from sessions.rglob("*.jsonl.zst")


def rollout_files(sessions: Path) -> Iterator[Path]:
    """All rollouts to read, each once."""
    return (path for path in every_rollout_file(sessions) if not is_spare_copy(path))


def segment_id(rollout: Path) -> str | None:
    """The second id in ``rollout-<time>-<session id>_<segment id>.jsonl``."""
    stem = rollout_stem(rollout)
    _, _, segment = stem.rpartition("_")
    return segment if segment != stem and segment else None


def find_rollouts(sessions: Path, ids: Iterable[str]) -> dict[str, list[Path]]:
    """Every rollout file of these sessions, by the id in its name."""
    found: dict[str, list[Path]] = {sid: [] for sid in ids}
    for path in every_rollout_file(sessions):
        stem = rollout_stem(path)
        if not stem.startswith("rollout-"):
            continue
        name = stem.rpartition("_")[0] or stem
        for sid in found:
            if name.endswith(f"-{sid}"):
                found[sid].append(path)
    return found


def _open_elsewhere(home: Path, ids: Iterable[str]) -> list[str]:
    """The sessions a running Codex has loaded (it keeps an flock on each)."""
    try:
        import fcntl
    except ImportError:  # Windows
        return []
    held = []
    for sid in ids:
        try:
            fd = os.open(home / "thread-writer-locks" / f"{sid}.lock", os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            held.append(sid)
        finally:
            os.close(fd)  # also releases the lock
    return held


def _remove_tree(folder: Path) -> None:
    while folder.exists():
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:  # another sesh is removing it too
            continue


def _put_back(home: Path, aside: Path) -> None:
    try:
        for saved in [p for p in aside.rglob("*") if p.is_file()]:
            original = home / saved.relative_to(aside)
            if not original.exists():
                original.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(saved, original)
                except FileNotFoundError:  # another sesh put it back first
                    continue
        _remove_tree(aside)
    except OSError as exc:
        raise CodexStoreError(
            f"the session's rollouts could not be put back ({exc}). They are in {aside}."
        ) from exc


def recover_rollouts(home: Path) -> None:
    """Put back what a killed delete had set aside, so it is listed again.

    Must run before the rollouts are listed: a sub-agent put back afterward
    would be missed by the delete that lists them.
    """
    if os.name == "nt":  # os.kill(pid, 0) is not a harmless probe there
        return
    for aside in home.glob(f"{ASIDE_PREFIX}*"):
        pid = aside.name[len(ASIDE_PREFIX):].partition("-")[0]
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            _put_back(home, aside)
        except (ValueError, OSError):
            continue


@contextmanager
def _kept_until_done(home: Path, rollouts: Iterable[Path]) -> Iterator[None]:
    """Keep a second name for each rollout, outside ``sessions/``. If the block
    raises (Ctrl-C included), any rollout that is gone is put back."""
    aside = Path(tempfile.mkdtemp(prefix=f"{ASIDE_PREFIX}{os.getpid()}-", dir=home))
    try:
        for rollout in rollouts:
            if not rollout.exists():
                continue
            copy = aside / rollout.relative_to(home)
            copy.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(rollout, copy)
            except OSError:
                shutil.copy2(rollout, copy)
        yield
    except BaseException:
        _put_back(home, aside)
        raise
    _remove_tree(aside)


# -- delete ------------------------------------------------------------------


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
    lines = [line for line in (result.stderr or result.stdout).splitlines() if line.strip()]
    errors = [line for line in lines if line.lower().startswith("error")]
    return (errors or lines or [f"exit status {result.returncode}"])[0].strip()


def delete_session_data(home: Path, root: str, rollouts: dict[str, list[Path]]) -> None:
    """Delete a session and its sub-agents from the databases and the disk.

    Call ``recover_rollouts`` before listing the rollouts.

    ``rollouts`` maps each session id (root and sub-agents) to its files.
    Raises ``CodexSessionLoaded`` at once if Codex holds any of them, and
    ``CodexStoreError`` if anything is left in the databases; the
    rollouts are then still in place, so the same delete can be retried.
    """
    if not home.is_dir():
        return
    ids = sorted((set(rollouts) | _spawned(home, [*rollouts, root])) - {root}) + [root]
    if busy := _open_elsewhere(home, ids):
        what = "this session" if root in busy else f"its sub-agent {busy[0]}"
        raise CodexSessionLoaded(
            f"Codex still has {what} loaded. If it is open, close it. Codex lets "
            "go about a minute after that, so then try again. Nothing was deleted.",
            home, ids,
        )
    held, known = stored_ids(home, ids, current_only=True)
    codex = shutil.which("codex")
    if codex is None and (held or not known):
        raise CodexStoreError(
            "Codex's databases hold a copy of this session, and removing it "
            "needs the `codex` command, which is not on PATH. Nothing was deleted."
        )
    files = [path for paths in rollouts.values() for path in paths]
    # Codex continues some sessions in a second file and files that part's
    # rows under the segment's own id, which `codex delete` does not accept.
    all_ids = ids + sorted({seg for path in files if (seg := segment_id(path))} - set(ids))
    with _kept_until_done(home, files):
        # Before, because a failure here is then found while nothing is lost;
        # after, because Codex does not always leave a segment's rows cleared.
        _clear_leftovers(home, all_ids)
        for sid in ids:
            if known and sid not in held:
                continue
            problem = _codex_delete(codex, home, sid)
            # Deleting one session can take its sub-agents along, so what is
            # left decides. The exit status does when the layout is unknown.
            left, known = stored_ids(home, [sid])
            if left or (problem and not known):
                raise CodexStoreError(
                    f"`codex delete --force {sid}` did not remove it from "
                    f"{left.get(sid, 'its databases')} "
                    f"({problem or 'it reported success'}). The session was kept."
                )
        _clear_leftovers(home, all_ids)
        left, _ = stored_ids(home, all_ids)
        if left:
            where = ", ".join(f"{sid} in {path}" for sid, path in sorted(left.items()))
            raise CodexStoreError(f"still stored: {where}. The session was kept.")
        for path in files:
            path.unlink(missing_ok=True)

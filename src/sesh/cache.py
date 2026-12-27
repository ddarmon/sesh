"""Metadata cache for fast subsequent launches."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sesh.models import Project, Provider, SessionMeta
from sesh.paths import CACHE_DIR

CACHE_FILE = CACHE_DIR / "sessions.json"
INDEX_FILE = CACHE_DIR / "index.json"
# v5 invalidates metadata computed before staged opencode undos were projected.
# v6 invalidates Claude metadata that counted ``api-request-blob`` records.
# v7 rebuilds Claude titles that used injected ``isMeta`` text and adds
# ``is_empty``.
# v8 lists Claude ``/branch`` sessions separately (``forked_from``/``forked_at``),
# excludes their copied usage, and titles from ``custom-title``/``ai-title``.
# v9 keeps Claude parallel tool calls stranded off the leaf chain when their
# results are written out of order.
# v10 rebuilds Codex titles and counts from completed UserMessage items.
# v11 no longer calls a Claude session empty when a line of it is damaged.
CACHE_VERSION = 11


@contextmanager
def _replacing(path: Path):
    """Write *path* whole: another sesh reading it sees the old file or the new one."""
    tmp = tempfile.NamedTemporaryFile(
        "w", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
    )
    try:
        with tmp:
            yield tmp
        os.replace(tmp.name, path)
    except BaseException:
        os.unlink(tmp.name)
        raise


def _session_to_dict(s: SessionMeta) -> dict:
    return {
        "id": s.id,
        "project_path": s.project_path,
        "provider": s.provider.value,
        "summary": s.summary,
        "timestamp": s.timestamp.isoformat(),
        "start_timestamp": s.start_timestamp.isoformat() if s.start_timestamp else None,
        "message_count": s.message_count,
        "model": s.model,
        "source_path": s.source_path,
        "input_tokens": s.input_tokens,
        "output_tokens": s.output_tokens,
        "cumulative_input_tokens": s.cumulative_input_tokens,
        "host": s.host,
        "subagent_count": s.subagent_count,
        "is_empty": s.is_empty,
        "forked_from": s.forked_from,
        "forked_at": s.forked_at.isoformat() if s.forked_at else None,
    }


def _dict_to_session(d: dict) -> SessionMeta:
    def _parse_dt(value, *, default: datetime | None) -> datetime | None:
        if isinstance(value, str):
            value = value.replace("Z", "+00:00")
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return default
        return default

    ts = d["timestamp"]
    timestamp = _parse_dt(ts, default=datetime.now(tz=timezone.utc))
    if timestamp is None:
        timestamp = datetime.now(tz=timezone.utc)

    start_timestamp = _parse_dt(d.get("start_timestamp"), default=None)

    return SessionMeta(
        id=d["id"],
        project_path=d["project_path"],
        provider=Provider(d["provider"]),
        summary=d["summary"],
        timestamp=timestamp,
        start_timestamp=start_timestamp,
        message_count=d.get("message_count", 0),
        model=d.get("model"),
        source_path=d.get("source_path"),
        input_tokens=d.get("input_tokens"),
        output_tokens=d.get("output_tokens"),
        cumulative_input_tokens=d.get("cumulative_input_tokens"),
        host=d.get("host"),
        subagent_count=d.get("subagent_count", 0),
        is_empty=d.get("is_empty", False),
        forked_from=d.get("forked_from"),
        forked_at=_parse_dt(d.get("forked_at"), default=None),
    )


class SessionCache:
    """File-based metadata cache keyed by source file path + mtime/size."""

    def __init__(self) -> None:
        self._cache: dict = {}
        self._load()

    def _load(self) -> None:
        if CACHE_FILE.is_file():
            try:
                with open(CACHE_FILE) as f:
                    self._cache = json.load(f)
            except (json.JSONDecodeError, OSError):
                self._cache = {}

    def save(self) -> None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with _replacing(CACHE_FILE) as f:
                json.dump(self._cache, f)
        except OSError:
            pass

    def get_sessions(self, file_path: str) -> list[SessionMeta] | None:
        """Return cached sessions if the file hasn't changed, else None."""
        entry = self._cache.get(file_path)
        if not entry or entry.get("cache_version") != CACHE_VERSION:
            return None

        try:
            stat = os.stat(file_path)
        except OSError:
            return None

        if stat.st_mtime != entry.get("mtime") or stat.st_size != entry.get("size"):
            return None

        try:
            return [_dict_to_session(d) for d in entry["sessions"]]
        except (KeyError, ValueError):
            return None

    def put_sessions(self, file_path: str, sessions: list[SessionMeta]) -> None:
        """Cache sessions for a file."""
        try:
            stat = os.stat(file_path)
        except OSError:
            return

        self._cache[file_path] = {
            "cache_version": CACHE_VERSION,
            "mtime": stat.st_mtime,
            "size": stat.st_size,
            "sessions": [_session_to_dict(s) for s in sessions],
        }

    def get_file_scan(self, file_path: str) -> dict | None:
        """Return a provider's cached per-file scan if the file is unchanged.

        Unlike :meth:`get_sessions`, the payload is an opaque JSON-serializable
        dict the provider builds itself (Claude keeps what it needs to merge
        files back into a directory's session list).
        """
        entry = self._cache.get(f"scan:{file_path}")
        if not entry or entry.get("cache_version") != CACHE_VERSION:
            return None
        try:
            stat = os.stat(file_path)
        except OSError:
            return None
        if stat.st_mtime != entry.get("mtime") or stat.st_size != entry.get("size"):
            return None
        scan = entry.get("scan")
        return scan if isinstance(scan, dict) else None

    def put_file_scan(self, file_path: str, scan: dict) -> None:
        """Cache a provider's per-file scan, keyed on the file's mtime/size."""
        try:
            stat = os.stat(file_path)
        except OSError:
            return
        self._cache[f"scan:{file_path}"] = {
            "cache_version": CACHE_VERSION,
            "mtime": stat.st_mtime,
            "size": stat.st_size,
            "scan": scan,
        }

    def prune_file_scans(self, dir_path: str, keep: set[str]) -> None:
        """Drop per-file scans directly under *dir_path* whose file is not in *keep*."""
        prefix = f"scan:{dir_path.rstrip('/')}/"
        for key in [k for k in self._cache if k.startswith(prefix)]:
            name = key[len(prefix):]
            if "/" not in name and name not in keep:
                del self._cache[key]

    def get_sessions_for_dir(self, dir_path: str) -> list[SessionMeta] | None:
        """Return cached sessions if no files in the directory have changed."""
        entry = self._cache.get(f"dir:{dir_path}")
        if not entry or entry.get("cache_version") != CACHE_VERSION:
            return None

        current_fp = self._dir_fingerprint(dir_path)
        if current_fp is None or current_fp != entry.get("fingerprint"):
            return None

        try:
            return [_dict_to_session(d) for d in entry["sessions"]]
        except (KeyError, ValueError):
            return None

    def put_sessions_for_dir(self, dir_path: str, sessions: list[SessionMeta]) -> None:
        """Cache sessions for a directory with a fingerprint of its files."""
        fp = self._dir_fingerprint(dir_path)
        if fp is None:
            return

        self._cache[f"dir:{dir_path}"] = {
            "cache_version": CACHE_VERSION,
            "fingerprint": fp,
            "sessions": [_session_to_dict(s) for s in sessions],
        }

    @staticmethod
    def _dir_fingerprint(dir_path: str) -> list | None:
        """Return a fingerprint based on JSONL file mtimes and sizes."""
        try:
            base = Path(dir_path)
            if not base.is_dir():
                return None
            entries = []
            for f in sorted(base.glob("*.jsonl")):
                if f.name.startswith("agent-"):
                    continue
                stat = f.stat()
                entries.append([f.name, stat.st_mtime, stat.st_size])
            return entries
        except OSError:
            return None


PROJECT_PATHS_FILE = CACHE_DIR / "project_paths.json"


def load_project_paths() -> dict[str, dict]:
    """Load cached {encoded_dir_name: {path, mtime}} mapping."""
    if not PROJECT_PATHS_FILE.is_file():
        return {}
    try:
        with open(PROJECT_PATHS_FILE) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_project_paths(mapping: dict[str, dict]) -> None:
    """Save the project path mapping to disk."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with _replacing(PROJECT_PATHS_FILE) as f:
            json.dump(mapping, f)
    except OSError:
        pass


def save_index(
    projects: dict[str, Project],
    sessions: dict[str, list[SessionMeta]],
) -> None:
    """Write the index file for fast CLI reads."""
    now = datetime.now(tz=timezone.utc).isoformat()

    proj_list = []
    for path, proj in sorted(projects.items()):
        proj_list.append({
            "path": proj.path,
            "display_name": proj.display_name,
            "providers": sorted(p.value for p in proj.providers),
            "session_count": proj.session_count,
            "latest_activity": proj.latest_activity.isoformat() if proj.latest_activity else None,
            "host": proj.host,
        })

    sess_list = []
    for path, sess in sessions.items():
        for s in sess:
            sess_list.append(_session_to_dict(s))

    data = {
        "refreshed_at": now,
        "projects": proj_list,
        "sessions": sess_list,
    }

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with _replacing(INDEX_FILE) as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


def load_index() -> dict | None:
    """Load the index file. Returns the parsed dict or None if missing/corrupt."""
    if not INDEX_FILE.is_file():
        return None
    try:
        with open(INDEX_FILE) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None

"""Per-file discovery scans, own-file reads, and cache-guided delete (Claude).

Each test checks the fast path against the whole-directory parse it replaces,
or checks that the fast path steps aside where it would not be equivalent.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from sesh.cache import SessionCache, _session_to_dict
from sesh.providers import claude
from sesh.providers.claude import ClaudeProvider
from tests.helpers import write_jsonl

A = "aaaaaaaa-0000-0000-0000-000000000001"
B = "bbbbbbbb-0000-0000-0000-000000000002"
C = "cccccccc-0000-0000-0000-000000000003"


def _turns(sid: str, n: int = 2, *, cwd: str = "/repo", start: int = 0,
           prefix: str | None = None, root: str | None = None) -> list[dict]:
    """A linear user/assistant conversation of *n* turns for session *sid*."""
    prefix = prefix or sid[:4]
    out: list[dict] = []
    parent = None
    for i in range(n):
        u = root if (i == 0 and root) else f"{prefix}-u{i}"
        a = f"{prefix}-a{i}"
        minute = start + i
        out.append({
            "type": "user", "sessionId": sid, "uuid": u, "parentUuid": parent,
            "cwd": cwd, "timestamp": f"2026-01-01T00:{minute:02d}:00Z",
            "message": {"role": "user", "content": f"{prefix} prompt {i}"},
        })
        out.append({
            "type": "assistant", "sessionId": sid, "uuid": a, "parentUuid": u,
            "cwd": cwd, "timestamp": f"2026-01-01T00:{minute:02d}:30Z",
            "message": {
                "role": "assistant", "model": "claude-x",
                "content": [{"type": "text", "text": f"{prefix} reply {i}"}],
                "usage": {"input_tokens": 10 + i, "output_tokens": 5},
            },
        })
        parent = a
    return out


@pytest.fixture()
def project(tmp_claude_dir: Path, tmp_cache_dir: Path) -> Path:
    project_dir = tmp_claude_dir / "projects" / "-repo"
    project_dir.mkdir(parents=True)
    return project_dir


def _whole(project_dir: Path) -> list[dict]:
    """The reference: the whole-directory parse, with no cache."""
    return [_session_to_dict(s) for s in ClaudeProvider()._parse_sessions(project_dir, "/repo")]


def _discover(cache: SessionCache) -> tuple[ClaudeProvider, list[dict]]:
    provider = ClaudeProvider(cache=cache)
    out: list[dict] = []
    for path, _ in provider.discover_projects():
        out += [_session_to_dict(s) for s in provider.get_sessions(path, cache=cache)]
    return provider, out


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scanned: list[str] = []
    original = ClaudeProvider._scan_file

    def spy(self, jsonl_file, keep_uuids=False):
        scanned.append(Path(jsonl_file).name)
        return original(self, jsonl_file, keep_uuids)

    monkeypatch.setattr(ClaudeProvider, "_scan_file", spy)
    return scanned


def test_per_file_discovery_matches_whole_directory_parse(project: Path) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 3))
    write_jsonl(project / f"{B}.jsonl", _turns(B, 1, start=10))
    (project / A / "subagents").mkdir(parents=True)
    (project / A / "subagents" / "agent-1.jsonl").write_text("{}\n")

    _, sessions = _discover(SessionCache())

    assert sessions == _whole(project)
    assert {s["id"]: s["subagent_count"] for s in sessions} == {A: 1, B: 0}


def test_only_the_changed_file_is_read_again(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 2))
    write_jsonl(project / f"{B}.jsonl", _turns(B, 2, start=10))
    cache = SessionCache()
    _discover(cache)
    cache.save()

    write_jsonl(project / f"{B}.jsonl", _turns(B, 4, start=10))
    scanned = _count_scans(monkeypatch)
    cache = SessionCache()
    _, sessions = _discover(cache)

    assert scanned == [f"{B}.jsonl"]
    assert sessions == _whole(project)


def test_added_and_removed_files_are_picked_up(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 2))
    write_jsonl(project / f"{B}.jsonl", _turns(B, 2, start=10))
    cache = SessionCache()
    _discover(cache)
    cache.save()

    (project / f"{B}.jsonl").unlink()
    write_jsonl(project / f"{C}.jsonl", _turns(C, 1, start=20, cwd="/repo"))
    scanned = _count_scans(monkeypatch)
    cache = SessionCache()
    _, sessions = _discover(cache)

    assert scanned == [f"{C}.jsonl"]
    assert {s["id"] for s in sessions} == {A, C}
    assert sessions == _whole(project)
    assert cache.get_file_scan(str(project / f"{A}.jsonl")) is not None
    assert f"scan:{project / f'{B}.jsonl'}" not in cache._cache


def test_project_path_vote_from_scans_matches_whole_directory(project: Path) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 5, cwd="/repo"))
    write_jsonl(project / f"{B}.jsonl", _turns(B, 2, cwd="/repo/sub", start=30))
    write_jsonl(project / f"{C}.jsonl", _turns(C, 1, cwd="/elsewhere", start=5))

    provider = ClaudeProvider(cache=SessionCache())
    from_scans = provider._project_path_from_scans("-repo", project)

    assert from_scans == claude._extract_project_path("-repo", project)
    assert from_scans == "/repo/sub"


def test_sessionless_summary_parses_the_whole_directory(project: Path) -> None:
    """A summary applied by leafUuid crosses files, so files are not merged."""
    write_jsonl(project / "0-summaries.jsonl", [
        {"type": "summary", "summary": "Carried title", "leafUuid": "aaaa-a0"},
    ])
    turns = _turns(A, 2)
    write_jsonl(project / f"{A}.jsonl", turns)
    cache = SessionCache()
    provider = ClaudeProvider(cache=cache)

    assert provider._parse_sessions_per_file(project, "/repo", cache) is None
    _, sessions = _discover(cache)
    assert sessions == _whole(project)
    assert sessions[0]["summary"] == "Carried title"


def test_session_split_across_files_parses_the_whole_directory(project: Path) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 1))
    write_jsonl(project / "other.jsonl", _turns(A, 1, start=10, prefix="more"))
    cache = SessionCache()
    provider = ClaudeProvider(cache=cache)

    assert provider._parse_sessions_per_file(project, "/repo", cache) is None
    _, sessions = _discover(cache)
    assert sessions == _whole(project)
    assert sessions[0]["message_count"] == 4


def test_redundant_copy_is_hidden_from_per_file_scans(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unmarked sessions sharing a root: the contained one is hidden, as before."""
    short = _turns(A, 1, prefix="same", root="shared-root")
    longer = _turns(B, 2, prefix="same", root="shared-root")
    write_jsonl(project / f"{A}.jsonl", short)
    write_jsonl(project / f"{B}.jsonl", longer)
    write_jsonl(project / f"{C}.jsonl", _turns(C, 1, start=40))
    cache = SessionCache()
    _, sessions = _discover(cache)
    cache.save()

    assert {s["id"] for s in sessions} == {B, C}
    assert sessions == _whole(project)

    # The uuids the comparison needs are cached with the scans: a second run
    # after an unrelated change reads only the changed file.
    write_jsonl(project / f"{C}.jsonl", _turns(C, 2, start=40))
    scanned = _count_scans(monkeypatch)
    _, again = _discover(SessionCache())
    assert scanned == [f"{C}.jsonl"]
    assert again == _whole(project)


def test_get_messages_reads_only_the_sessions_own_file(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 2))
    write_jsonl(project / f"{B}.jsonl", _turns(B, 2, start=10))
    provider = ClaudeProvider()
    session = next(s for s in provider._parse_sessions(project, "/repo") if s.id == A)

    opened: list[str] = []
    real_open = open

    def spy(path, *args, **kwargs):
        opened.append(Path(path).name)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy)
    messages = provider.get_messages(session)

    assert set(opened) == {f"{A}.jsonl"}
    assert [m.content for m in messages] == [
        "aaaa prompt 0", "aaaa reply 0", "aaaa prompt 1", "aaaa reply 1",
    ]


def test_get_messages_scans_the_directory_without_an_own_file(project: Path) -> None:
    write_jsonl(project / "one.jsonl", _turns(A, 1))
    write_jsonl(project / "two.jsonl", _turns(A, 1, start=10, prefix="more"))
    provider = ClaudeProvider()
    session = provider._parse_sessions(project, "/repo")[0]

    assert len(provider.get_messages(session)) == 4


def _delete(project: Path, sid: str, cache: SessionCache | None) -> ClaudeProvider:
    provider = ClaudeProvider(cache=cache)
    session = next(s for s in ClaudeProvider()._parse_sessions(project, "/repo") if s.id == sid)
    provider.delete_session(session)
    return provider


def test_delete_with_current_scans_reads_no_other_file(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 2))
    write_jsonl(project / f"{B}.jsonl", _turns(B, 2, start=10))
    cache = SessionCache()
    _discover(cache)
    cache.save()
    kept = (project / f"{B}.jsonl").read_bytes()

    opened: list[str] = []
    real_open = open

    def spy(path, *args, **kwargs):
        opened.append(Path(path).name)
        return real_open(path, *args, **kwargs)

    session = next(s for s in ClaudeProvider()._parse_sessions(project, "/repo") if s.id == A)
    with monkeypatch.context() as patch:
        patch.setattr(
            claude, "_may_mention",
            lambda *a: pytest.fail("byte search ran despite a current scan"),
        )
        patch.setattr("builtins.open", spy)
        ClaudeProvider().delete_session(session)  # loads the saved cache itself

    assert f"{B}.jsonl" not in opened
    assert not (project / f"{A}.jsonl").exists()
    assert (project / f"{B}.jsonl").read_bytes() == kept


def test_delete_removes_records_from_every_file_holding_them(project: Path) -> None:
    """Shared file: with or without scans, the session's lines go everywhere."""
    for use_cache in (False, True):
        for f in project.glob("*.jsonl"):
            f.unlink()
        write_jsonl(project / f"{A}.jsonl", _turns(A, 1))
        write_jsonl(project / "shared.jsonl", _turns(A, 1, start=10, prefix="more") + _turns(B, 1, start=20))
        cache = None
        if use_cache:
            cache = SessionCache()
            _discover(cache)

        _delete(project, A, cache)

        assert not (project / f"{A}.jsonl").exists()
        remaining = ClaudeProvider()._parse_sessions(project, "/repo")
        assert [s.id for s in remaining] == [B]
        assert A not in (project / "shared.jsonl").read_text()


def test_delete_does_not_trust_a_scan_of_a_changed_file(project: Path) -> None:
    write_jsonl(project / f"{A}.jsonl", _turns(A, 1))
    write_jsonl(project / "shared.jsonl", _turns(B, 1, start=20))
    cache = SessionCache()
    _discover(cache)
    # The file gains records of A after the scan was cached.
    write_jsonl(project / "shared.jsonl", _turns(B, 1, start=20) + _turns(A, 1, start=30, prefix="late"))

    _delete(project, A, cache)

    assert A not in (project / "shared.jsonl").read_text()
    assert B in (project / "shared.jsonl").read_text()


def test_may_mention_finds_a_needle_across_a_chunk_boundary(tmp_path: Path) -> None:
    needle = b"needle-id"
    path = tmp_path / "big.jsonl"
    path.write_bytes(b"x" * ((1 << 20) - 4) + needle + b"y" * 10)

    assert claude._may_mention(path, needle)
    assert not claude._may_mention(path, b"absent-id")
    # Unreadable: say "maybe" so the caller parses it.
    assert claude._may_mention(tmp_path / "missing.jsonl", needle)


def test_file_scan_cache_is_keyed_on_mtime_and_size(tmp_path: Path, tmp_cache_dir: Path) -> None:
    path = tmp_path / "a.jsonl"
    path.write_text("one\n")
    cache = SessionCache()
    cache.put_file_scan(str(path), {"ids": ["x"]})
    assert cache.get_file_scan(str(path)) == {"ids": ["x"]}

    path.write_text("one\ntwo\n")
    assert cache.get_file_scan(str(path)) is None

    cache.put_file_scan(str(path), {"ids": ["y"]})
    stat = path.stat()
    os.utime(path, (stat.st_atime, stat.st_mtime + 5))
    assert cache.get_file_scan(str(path)) is None

    cache.put_file_scan(str(path), {"ids": ["z"]})
    cache.prune_file_scans(str(tmp_path), set())
    assert cache.get_file_scan(str(path)) is None

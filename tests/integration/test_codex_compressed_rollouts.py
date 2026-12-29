"""Codex can compress idle rollouts in place: X.jsonl becomes X.jsonl.zst."""

from __future__ import annotations

import json
import random
import shutil

import pytest

from sesh import move, search
from sesh.models import Provider
from sesh.providers.codex import CodexProvider
from sesh.providers.codex_store import find_rollouts, segment_id
from sesh.read_errors import collect
from sesh.textio import _zstd, open_exact, open_text, replace_file

SID = "019a498e-b554-71c2-9dde-986f1779d7b2"
NAME = f"rollout-2026-12-23T00-00-00-{SID}.jsonl"


def records(prompt="find the needle", cwd="/work/repo"):
    return [
        {"type": "session_meta", "timestamp": "2026-12-23T00:00:00Z",
         "payload": {"id": SID, "cwd": cwd}},
        {"type": "event_msg", "timestamp": "2026-12-23T00:00:01Z",
         "payload": {"type": "user_message", "message": prompt}},
        {"type": "response_item", "timestamp": "2026-12-23T00:00:02Z",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "Done."}]}},
    ]


def write(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(e) + "\n" for e in entries).encode()
    path.write_bytes(_zstd().compress(data) if path.suffix == ".zst" else data)
    return path


@pytest.fixture
def day(tmp_codex_dir, tmp_search_dirs, monkeypatch):
    monkeypatch.setattr(move, "CODEX_DIR", tmp_codex_dir)
    return tmp_codex_dir / "2026" / "12" / "23"


@pytest.fixture(params=["zstd command", "no zstd command"])
def zstd_command(request, monkeypatch):
    if not shutil.which("rg"):
        pytest.skip("rg not found on PATH")
    which = shutil.which
    if request.param == "zstd command":
        if not which("zstd"):
            pytest.skip("zstd not found on PATH")
    else:
        monkeypatch.setattr(search.shutil, "which", lambda c: None if c == "zstd" else which(c))


def contents(session):
    return [m.content for m in CodexProvider().get_messages(session)]


def test_listed_and_read(day) -> None:
    write(day / (NAME + ".zst"), records())
    (session,) = CodexProvider().get_sessions("/work/repo")
    assert (session.id, session.summary, session.message_count) == (SID, "find the needle", 2)
    assert contents(session) == ["find the needle", "Done."]


def test_legacy_rollout_id_has_no_extension(day) -> None:
    write(day / "rollout-old.jsonl.zst", [
        {"payload": {"content": [{"text": "<cwd>/work/repo</cwd>"}]}}])
    assert [s.id for s in CodexProvider().get_sessions("/work/repo")] == ["rollout-old"]


@pytest.mark.parametrize("before, after", [("", ".zst"), (".zst", "")])
def test_a_path_from_before_the_change_still_reads(day, before, after) -> None:
    old = write(day / (NAME + before), records())
    (session,) = CodexProvider().get_sessions("/work/repo")
    old.unlink()
    write(day / (NAME + after), records())
    assert contents(session) == ["find the needle", "Done."]


def test_plain_file_wins_over_a_spare_copy(day, zstd_command) -> None:
    write(day / NAME, records("needle, plain"))
    write(day / (NAME + ".zst"), records("needle, compressed"))
    (session,) = CodexProvider().get_sessions("/work/repo")
    assert session.summary == "needle, plain"
    assert [r.matched_line for r in search.ripgrep_search("needle")] == ["needle, plain"]


def test_search(day, zstd_command) -> None:
    path = write(day / (NAME + ".zst"), records())
    for query in ("NEEDLE", "need.e"):
        (hit,) = search.ripgrep_search(query)
        assert (hit.provider, hit.session_id, hit.project_path, hit.file_path) == (
            Provider.CODEX, SID, "/work/repo", str(path))
        assert hit.matched_line == "find the needle"
    assert search.ripgrep_search("absent") == []


def test_search_finds_an_early_match_in_a_long_rollout(day, zstd_command) -> None:
    """Stopping ripgrep at the first match made it drop files like these."""
    # Random text, because zstd is done with a repetitive file at once.
    noise = random.Random(0)
    filler = [{"type": "event_msg", "payload": {
        "type": "other", "text": noise.randbytes(5000).hex()}} for _ in range(300)]
    for n in range(8):
        sid = SID[:-1] + str(n)
        entries = records()
        entries[0]["payload"]["id"] = sid
        write(day / f"rollout-t-{sid}.jsonl.zst", entries + filler)
    assert len(search.ripgrep_search("needle")) == 8


def test_search_looks_past_a_match_outside_the_messages(day, zstd_command) -> None:
    entries = records()
    entries[0]["payload"]["note"] = "needle"
    write(day / (NAME + ".zst"), entries)
    assert [r.matched_line for r in search.ripgrep_search("needle")] == ["find the needle"]


def test_move_rewrites_and_stays_compressed(day) -> None:
    path = write(day / (NAME + ".zst"), records())
    assert move._dry_run_codex("/work/repo").files_modified == 1
    assert CodexProvider().move_project("/work/repo", "/new").files_modified == 1
    assert [p.name for p in day.iterdir()] == [path.name]
    assert _zstd().decompress(path.read_bytes()).count(b'"/new"') == 1
    assert [s.id for s in CodexProvider().get_sessions("/new")] == [SID]


def test_delete_removes_every_file(day) -> None:
    write(day / NAME, records())
    write(day / (NAME + ".zst"), records())
    write(day / f"{NAME.removesuffix('.jsonl')}_seg.jsonl.zst", records())
    (session, *_) = CodexProvider().get_sessions("/work/repo")
    CodexProvider().delete_session(session)
    assert list(day.iterdir()) == []


def test_names(day) -> None:
    path = write(day / f"rollout-t-{SID}_seg.jsonl.zst", records())
    assert segment_id(path) == "seg"
    assert find_rollouts(day, [SID]) == {SID: [path]}


@pytest.mark.parametrize("damage", [lambda b: b[: len(b) // 2], lambda b: b"not zstd"])
def test_damaged_file_costs_only_itself(day, damage) -> None:
    write(day / (NAME + ".zst"), records())
    bad = write(day / "rollout-bad.jsonl.zst", records())
    (session,) = [s for s in CodexProvider().get_sessions("/work/repo")
                  if s.source_path.endswith(NAME + ".zst")]
    bad.write_bytes(damage(bad.read_bytes()))
    assert [s.id for s in CodexProvider().get_sessions("/work/repo")] == [SID]
    session.source_path = str(bad)
    with collect() as problems:
        CodexProvider().get_messages(session)
    assert "damaged zstd file" in problems[0]


def test_rewrite_keeps_undecodable_bytes(tmp_path) -> None:
    path = tmp_path / "x.jsonl.zst"
    path.write_bytes(_zstd().compress(b"a\xff\r\nb\n"))
    with open_exact(path) as f:
        lines = list(f)
    replace_file(path, lines, ".tmp")
    assert _zstd().decompress(path.read_bytes()) == b"a\xff\r\nb\n"
    with open_text(path) as f:
        assert f.read() == "a\ufffd\nb\n"

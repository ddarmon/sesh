"""Deleting a Codex session also clears the copy in Codex's databases."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from sesh.models import Provider
from sesh.providers.codex import CodexProvider
from sesh.providers.codex_store import CodexStoreError
from tests.helpers import make_session, write_jsonl

# A stand-in for `codex delete --force ID`; EFFECT is what it does.
FAKE = """#!/bin/sh
echo "$CODEX_HOME $*" >> "$CODEX_HOME/calls"
[ "$1 $2" = "delete --force" ] || exit 2
{effect}
"""
WORKS = """sqlite3 "$CODEX_HOME/state_5.sqlite" "delete from threads where id='$3'"
sqlite3 "$CODEX_HOME/thread_history_1.sqlite" "delete from thread_items where thread_id='$3'" """


def _db(path: Path, *statements: str) -> None:
    conn = sqlite3.connect(path)
    for statement in statements:
        conn.execute(statement)
    conn.commit()
    conn.close()


def _rows(path: Path, query: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


@pytest.fixture
def home(tmp_codex_dir: Path) -> Path:
    home = tmp_codex_dir.parent
    for sid, source in (("s1", "cli"), ("kid", {"subagent": {"other": "guardian"}}), ("s2", "cli")):
        write_jsonl(tmp_codex_dir / f"rollout-{sid}.jsonl", [{
            "type": "session_meta", "timestamp": "2026-12-01T00:00:00Z",
            "payload": {"id": sid, "session_id": "s1" if sid == "kid" else sid, "cwd": "/p", "source": source},
        }])
    _db(home / "state_5.sqlite", "create table threads (id text)",
        "insert into threads values ('s1'), ('kid'), ('s2')")
    _db(home / "thread_history_1.sqlite", "create table thread_items (thread_id text, item_json text)",
        "insert into thread_items values ('s1', 'secret'), ('s2', 'mentions s1')")
    _db(home / "turn_metadata_1.sqlite", "create table turns (id integer primary key, rollout text)",
        "create table facts (turn integer, payload blob)",
        "insert into turns values (1, 's1'), (2, 's2')", "insert into facts values (1, 'secret'), (2, 'kept')")
    return home


def _codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effect: str | None) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if effect is not None:
        (bin_dir / "codex").write_text(FAKE.format(effect=effect))
        (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]))


def _delete(home: Path) -> None:
    CodexProvider().delete_session(make_session(
        id="s1", provider=Provider.CODEX, source_path=str(home / "sessions" / "rollout-s1.jsonl")))


def test_clears_the_session_and_its_children_only(home, tmp_path, monkeypatch) -> None:
    _codex(tmp_path, monkeypatch, WORKS)
    _delete(home)

    assert (home / "calls").read_text().splitlines() == [
        f"{home} delete --force kid", f"{home} delete --force s1"]
    assert _rows(home / "state_5.sqlite", "select id from threads") == [("s2",)]
    assert _rows(home / "thread_history_1.sqlite", "select thread_id from thread_items") == [("s2",)]
    assert _rows(home / "turn_metadata_1.sqlite", "select payload from facts") == [("kept",)]
    assert [p.name for p in (home / "sessions").iterdir()] == ["rollout-s2.jsonl"]


def test_a_failed_exit_is_fine_when_nothing_is_left(home, tmp_path, monkeypatch) -> None:
    _codex(tmp_path, monkeypatch, WORKS + "\nexit 1")
    _delete(home)
    assert not (home / "sessions" / "rollout-s1.jsonl").exists()


@pytest.mark.parametrize(("effect", "message"), [
    (None, "not on PATH"),
    ("echo locked >&2; exit 1", "locked"),
    ("exit 0", "still hold"),
])
def test_a_remaining_copy_raises_and_keeps_the_rollout(home, tmp_path, monkeypatch, effect, message) -> None:
    _codex(tmp_path, monkeypatch, effect)
    with pytest.raises(CodexStoreError, match=message):
        _delete(home)
    assert (home / "sessions" / "rollout-s1.jsonl").exists()
    assert (home / "sessions" / "rollout-kid.jsonl").exists()


def test_no_databases_start_no_process(home, tmp_path, monkeypatch) -> None:
    _codex(tmp_path, monkeypatch, "exit 1")
    for path in home.glob("*.sqlite"):
        path.unlink()
    _delete(home)
    assert not (home / "calls").exists()
    assert not (home / "sessions" / "rollout-s1.jsonl").exists()


@pytest.mark.parametrize("works", [True, False])
def test_an_unknown_layout_goes_by_the_exit_status(home, tmp_path, monkeypatch, works) -> None:
    _codex(tmp_path, monkeypatch, "exit 0" if works else "echo no such session >&2; exit 1")
    for path in home.glob("*.sqlite"):
        path.unlink()
    _db(home / "state_9.sqlite", "create table threads (key text)")
    if works:
        _delete(home)
        assert len((home / "calls").read_text().splitlines()) == 2
    else:
        with pytest.raises(CodexStoreError, match="no such session"):
            _delete(home)
    assert (home / "sessions" / "rollout-s1.jsonl").exists() is not works


def test_an_unreadable_database_raises(home, tmp_path, monkeypatch) -> None:
    _codex(tmp_path, monkeypatch, WORKS)
    (home / "state_5.sqlite").write_bytes(b"not a database" * 100)
    with pytest.raises(CodexStoreError, match="could not read"):
        _delete(home)
    assert (home / "sessions" / "rollout-s1.jsonl").exists()

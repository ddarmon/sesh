"""``sesh export --batch`` with real provider files, from two hosts."""

import io
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

import pytest

from sesh import cli
from sesh.models import Provider, SessionMeta
from sesh.read_errors import collect, note

SID = "019a0000-0000-7000-8000-00000000000a"
CHILD = "019a0000-0000-7000-8000-00000000000c"
TS = "2026-12-23T00:00:00Z"

unreadable_works = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file permissions to apply")


def jsonl(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def claude_user(text):
    return {"type": "user", "sessionId": SID, "cwd": "/p", "timestamp": TS,
            "message": {"role": "user", "content": text}}


def codex_user(text):
    return {"type": "event_msg", "timestamp": TS, "payload": {"type": "user_message", "message": text}}


@pytest.fixture
def archive(tmp_path):
    """The same two sessions on two hosts, each host with its own text."""
    files = {}
    for host in ("laptop", "desktop"):
        project = tmp_path / "agg" / host / ".claude" / "projects" / "-p"
        rollouts = tmp_path / "agg" / host / ".codex" / "sessions" / "2026" / "12" / "23"
        files[host, "claude"] = jsonl(project / f"{SID}.jsonl", claude_user(f"claude {host}"))
        files[host, "claude agent"] = jsonl(
            project / SID / "subagents" / "agent-1.jsonl", claude_user(f"claude agent {host}"))
        files[host, "codex"] = jsonl(
            rollouts / f"rollout-2026-12-23T00-00-00-{SID}.jsonl",
            {"type": "session_meta", "timestamp": TS,
             "payload": {"id": SID, "cwd": "/p", "timestamp": TS}},
            codex_user(f"codex {host}"))
        jsonl(rollouts / f"rollout-2026-12-23T00-01-00-{CHILD}.jsonl",
              {"type": "session_meta", "timestamp": TS, "payload": {
                  "id": CHILD, "session_id": SID, "cwd": "/p", "timestamp": TS,
                  "source": {"subagent": {"thread_spawn": {"parent_thread_id": SID}}}}},
              codex_user(f"codex agent {host}"))
    return tmp_path / "agg", files


@pytest.fixture
def export(archive, monkeypatch, capsys):
    def run(*requests):
        monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(r) + "\n" for r in requests)))
        monkeypatch.setattr(sys, "argv", ["sesh", "--aggregation-root", str(archive[0]), "export", "--batch"])
        cli.main()
        return {(r["host"], r["provider"]): r
                for r in map(json.loads, capsys.readouterr().out.splitlines())}
    return run


BOTH = [dict(provider="claude", id=SID), dict(provider="codex", id=SID)]


def test_each_session_is_read_by_its_provider_and_host(export):
    out = export(*BOTH)
    assert {k: [m["content"] for m in r["messages"]] for k, r in out.items()} == {
        (h, p): [f"{p} {h}"] for h in ("laptop", "desktop") for p in ("claude", "codex")}
    for (host, provider), line in out.items():
        (agent,) = line["subagents"]
        assert [m["content"] for m in agent["messages"]] == [f"{provider} agent {host}"]


@unreadable_works
def test_unreadable_is_an_error_not_an_empty_session(archive, export):
    _, files = archive
    export(*BOTH)  # indexed while still readable
    for key in (("laptop", "claude"), ("laptop", "codex"), ("desktop", "claude agent")):
        files[key].chmod(0)
    out = export(*BOTH)
    for provider in ("claude", "codex"):
        bad = out["laptop", provider]
        assert "PermissionError" in bad["error"] and "messages" not in bad
        assert bad["project_path"] == "/p"
    assert "PermissionError" in out["desktop", "claude"]["subagents_error"]
    assert out["desktop", "claude"]["messages"] and out["desktop", "codex"]["messages"]


def test_claude_transcript_deleted_after_listing(archive, export, monkeypatch):
    # The index names the project folder, which is still there.
    index = {"sessions": [dict(
        id=SID, provider="claude", host="laptop", project_path="/p", summary="s", model=None,
        timestamp="2026-12-23T00:00:00+00:00", source_path=str(archive[1]["laptop", "claude"].parent))]}
    archive[1]["laptop", "claude"].unlink()
    monkeypatch.setattr(cli, "_refresh_index", lambda *a, **k: index)
    assert "no transcript" in export(BOTH[0])["laptop", "claude"]["error"]


def _sqlite(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(path).executescript("create table blobs(id, data); create table session(id);")
    return path


@unreadable_works
@pytest.mark.parametrize("name, source, broken", [
    ("AGY", "t.jsonl", "t.jsonl"), ("CLAUDE", "t.jsonl", "t.jsonl"),
    ("CLINE", "t.json", "t.json"), ("CODEX", "t.jsonl", "t.jsonl"),
    ("COPILOT", "s", "s/events.jsonl"), ("CURSOR", "t.txt", "t.txt"),
    ("CURSOR", "store.db", "store.db"), ("GEMINI", "t.json", "t.json"),
    ("OPENCODE", "opencode.db", "opencode.db"),
    ("OPENCODE", f"storage/session/x/{SID}.json", f"storage/message/{SID}/m.json"),
    ("PI", "t.jsonl", "t.jsonl"),
])
def test_every_provider_tells_unreadable_from_empty(tmp_path, name, source, broken):
    file = tmp_path / broken
    file.parent.mkdir(parents=True, exist_ok=True)
    _sqlite(file) if broken.endswith(".db") else file.write_text("{}\n")
    file.chmod(0)
    session = SessionMeta(id=SID, project_path="/p", provider=Provider[name], summary="",
                          timestamp=datetime.now(timezone.utc), source_path=str(tmp_path / source))
    provider = cli._provider_for_session(session, None)
    with collect() as problems:
        try:
            messages = provider.get_messages(session)
        except Exception as exc:  # also reported by batch export
            problems.append(str(exc))
            messages = []
    assert messages == [] and problems


def test_notes_are_dropped_unless_someone_listens():
    note("before")
    with collect() as heard:
        note(OSError("during"))
    note("after")
    assert heard == ["OSError: during"]

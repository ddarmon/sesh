"""One damaged file must not hide the other sessions of its provider."""

import json

import pytest

from sesh import move
from sesh.cache import SessionCache
from sesh.discovery import _run_discovery, discover_all
from sesh.models import encode_claude_path, encode_cursor_path
from sesh.providers.claude import ClaudeProvider
from sesh.providers.codex import CodexProvider
from sesh.providers.copilot import CopilotProvider
from sesh.providers.cursor import CursorProvider
from sesh.providers.pi import PiProvider
from sesh.search import ripgrep_search

GOOD, BAD = ("019a0000-0000-7000-8000-00000000000a", "019a0000-0000-7000-8000-00000000000b")
TS = "2026-12-23T00:00:00Z"


def lines(*entries):
    return b"".join(json.dumps(e).encode() + b"\n" for e in entries)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def claude(home, sid, cwd):
    return write(home / ".claude/projects" / cwd.replace("/", "-") / f"{sid}.jsonl", lines(
        {"type": "user", "sessionId": sid, "cwd": cwd, "timestamp": TS, "uuid": sid,
         "message": {"role": "user", "content": "hello"}}))


def codex(home, sid, cwd):
    return write(home / f".codex/sessions/2026/12/23/rollout-2026-12-23T00-00-00-{sid}.jsonl", lines(
        {"type": "session_meta", "timestamp": TS, "payload": {"id": sid, "cwd": cwd, "timestamp": TS}},
        {"type": "event_msg", "timestamp": TS, "payload": {"type": "user_message", "message": "hello"}}))


def pi(home, sid, cwd):
    return write(home / f".pi/agent/sessions/--{cwd.strip('/')}--/{TS}_{sid}.jsonl", lines(
        {"type": "session", "id": sid, "timestamp": TS, "cwd": cwd},
        {"type": "message", "id": "1", "parentId": None, "timestamp": TS,
         "message": {"role": "user", "content": "hello"}}))


def copilot(home, sid, cwd):
    folder = home / ".copilot/session-state" / sid
    write(folder / "workspace.yaml", f"id: {sid}\ncwd: {cwd}\ncreated_at: {TS}\nupdated_at: {TS}\n".encode())
    return write(folder / "events.jsonl", lines(
        {"type": "user.message", "timestamp": TS, "data": {"content": "hello"}}))


def gemini(home, sid, cwd):
    slug = cwd.strip("/")
    write(home / ".gemini/tmp" / slug / ".project_root", cwd.encode())
    return write(home / ".gemini/tmp" / slug / f"chats/session-2026-12-23T00-00-{sid[-8:]}.json",
                 json.dumps({"sessionId": sid, "startTime": TS, "lastUpdated": TS, "messages": [
                     {"type": "user", "timestamp": TS, "content": "hello"}]}, indent=1).encode())


def cursor(home, sid, cwd):
    storage = CursorProvider(base_dir=home)._workspace_storage
    write(storage / cwd.strip("/") / "workspace.json", json.dumps({"folder": f"file://{cwd}"}).encode())
    return write(home / ".cursor/projects" / encode_cursor_path(cwd) / "agent-transcripts" / f"{sid}.txt",
                 b"user:\nhello\nassistant:\nhi\n")


def agy(home, sid, cwd):
    return write(home / ".gemini/antigravity-cli/brain" / sid / ".system_generated/logs/transcript_full.jsonl",
                 lines({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                        "content": "hello", "created_at": TS}))


DAMAGE = {
    "bad byte": b'{"x": "\xff"}\n', "number": b"5\n", "list": b"[1]\n", "null": b"null\n",
    "cut off": b'{"type": "us\n', "nul bytes": b"\0" * 64 + b"\n",
}


@pytest.mark.parametrize("where", ["start", "end"])
@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("make", [claude, codex, pi, copilot, gemini, cursor, agy])
def test_healthy_sessions_stay_listed(tmp_path, capsys, make, damage, where):
    home = tmp_path / "agg" / "host"
    make(home, GOOD, "/good")
    # Both sides of the healthy project in listing order.
    for sid, cwd in ((BAD, "/a"), (BAD[:-1] + "c", "/z")):
        file = make(home, sid, cwd)
        junk, data = DAMAGE[damage], file.read_bytes()
        file.write_bytes(junk + data if where == "start" else data + junk)
    _projects, sessions = discover_all(aggregation_root=tmp_path / "agg")
    ids = {s.id for group in sessions.values() for s in group}
    assert GOOD in ids
    if damage == "bad byte" and where == "end" and make is not gemini:
        assert BAD in ids  # only the damaged text is lost
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("make, provider", [
    (claude, ClaudeProvider), (codex, CodexProvider), (pi, PiProvider), (copilot, CopilotProvider)])
def test_moving_a_project_keeps_bad_bytes(tmp_path, make, provider):
    file = make(tmp_path, BAD, "/old")
    if make is copilot:
        file = file.with_name("workspace.yaml")
        extra = b"name: \xff\n"
    else:
        extra = b'{"cwd": "/other", "x": "\xff"}\r\n[1]\n'
    file.write_bytes(file.read_bytes() + extra)
    report = provider(base_dir=tmp_path).move_project("/old", "/new")
    assert report.success, report.error
    if make is claude:
        file = tmp_path / ".claude/projects" / encode_claude_path("/new") / file.name
    elif make is pi:
        (file,) = (tmp_path / ".pi").rglob("*.jsonl")
    data = file.read_bytes()
    assert data.endswith(extra) and b"/new" in data and b"/old" not in data


CWD_TEXT = '{"type": "response_item", "payload": {"content": [{"text": "<cwd>%s</cwd> caf\u00e9 '


@pytest.mark.parametrize("make, provider, record", [
    (codex, CodexProvider,
     '{"type": "session_meta", "payload": {"cwd": "%s", "x": "caf\u00e9 BAD \\ud83d"}}'),
    (codex, CodexProvider, CWD_TEXT + 'BAD \\ud83d"}]}}'),
    (pi, PiProvider, '{"type": "session", "cwd": "%s", "x": "caf\u00e9 BAD \\ud83d"}'),
])
def test_changed_codex_and_pi_records_keep_their_bad_bytes(tmp_path, make, provider, record):
    file = make(tmp_path, BAD, "/old")
    data = record.encode().replace(b"BAD", b"\xff") + b"\n"
    file.write_bytes(data.replace(b"%s", b"/old"))
    assert provider(base_dir=tmp_path).move_project("/old", "/new").success
    if make is pi:
        (file,) = (tmp_path / ".pi").rglob("*.jsonl")
    assert file.read_bytes() == data.replace(b"%s", b"/new")


@pytest.mark.parametrize("damage", [b"\xff", b"[1]", b"{"])
def test_cursor_move_passes_over_a_damaged_workspace_file(tmp_cursor_dirs, monkeypatch, damage):
    storage = tmp_cursor_dirs["workspace_storage"]
    monkeypatch.setattr(move, "WORKSPACE_STORAGE", storage)
    write(storage / "a" / "workspace.json", damage)
    good = write(storage / "b" / "workspace.json", b'{"folder": "file:///old"}')
    write(storage / "c" / "workspace.json", damage)
    assert move._dry_run_cursor("/old", "/new").files_modified == 1
    report = CursorProvider().move_project("/old", "/new")
    assert report.success and report.files_modified == 1
    assert json.loads(good.read_bytes())["folder"] == "file:///new"


@pytest.mark.parametrize("make, needs", [
    (claude, move._claude_file_needs_cwd_rewrite), (codex, move._codex_file_needs_rewrite),
    (pi, move._pi_file_needs_rewrite)])
def test_dry_run_reads_damaged_files(tmp_path, make, needs):
    file = make(tmp_path, BAD, "/old")
    file.write_bytes(file.read_bytes() + b'{"x": "\xff"}\n[1]\n')
    assert needs(file, "/old") and not needs(file, "/other")
    file.write_bytes(b"[1]\n" + b'"\xff"\n')
    assert not needs(file, "/old")


def test_a_session_with_a_damaged_line_is_not_called_empty(tmp_path):
    file = claude(tmp_path, BAD, "/p")
    command = {"type": "user", "sessionId": BAD, "cwd": "/p", "timestamp": TS, "uuid": "c",
               "message": {"role": "user", "content": "<command-name>/model</command-name>"}}
    provider = ClaudeProvider(base_dir=tmp_path)
    for data, empty in ((lines(command), True), (lines(command) + b'{"type": "user", \xff\n', False)):
        file.write_bytes(data)
        (session,) = provider.get_sessions(next(provider.discover_projects())[0])
        assert session.is_empty is empty


HUGE, DEEP = b'{"x": ' + b"9" * 5000 + b"}\n", b"[" * 200_000 + b"\n"
WRONG_TYPES = [
    (claude, lines({"sessionId": BAD, "cwd": {"a": 1}, "timestamp": TS})),
    (codex, lines({"type": "session_meta", "payload": "x"})),
    (codex, lines({"type": "session_meta", "payload": {"id": 5, "cwd": "/a"}})),
    (codex, lines({"type": "session_meta", "payload": {"id": "x", "cwd": ["/a"]}})),
    (codex, lines({"type": "session_meta", "payload": {"id": "x", "cwd": "/a"}},
                  {"type": "event_msg", "payload": {"type": "token_count", "info": "x"}})),
    (copilot, lines({"type": "user.message", "data": None})),
    (copilot, lines({"type": "user.message", "data": {"content": {"a": 1}}})),
    (pi, lines({"type": "session", "id": "x", "cwd": 5})),
    (gemini, b'{"sessionId": 5, "messages": 5}'),
] + [(make, junk) for make in (claude, codex, copilot, pi, gemini) for junk in (HUGE, DEEP)]


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("make, data", WRONG_TYPES)
def test_unexpected_content_costs_at_most_its_project(tmp_path, tmp_cache_dir, make, data, cached):
    home = tmp_path / "agg" / "host"
    make(home, GOOD, "/good")
    for sid, cwd in ((BAD, "/a"), (BAD[:-1] + "c", "/z")):
        make(home, sid, cwd).write_bytes(data)
    cache = SessionCache() if cached else None
    _projects, sessions = discover_all(cache, aggregation_root=tmp_path / "agg")
    assert GOOD in {s.id for group in sessions.values() for s in group}


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("make, data", [
    # Claude indexes a project at a time, so only its object-valued cwd is here.
    case for case in WRONG_TYPES if case[0] is not claude or case[1] not in (HUGE, DEEP)])
def test_unexpected_content_spares_the_same_project(tmp_path, tmp_cache_dir, make, data, cached):
    home = tmp_path / "agg" / "host"
    make(home, GOOD, "/p")
    for sid in ("019a0000-0000-7000-8000-000000000001", BAD):  # listed before and after it
        make(home, sid, "/p").write_bytes(data)
    cache = SessionCache() if cached else None
    _projects, sessions = discover_all(cache, aggregation_root=tmp_path / "agg")
    assert GOOD in {s.id for group in sessions.values() for s in group}


@pytest.mark.parametrize("damage", [b"\xff", b"[1]", b'{"folder": 5}'])
def test_damaged_cursor_workspace_file_hides_nothing(tmp_path, damage):
    home = tmp_path / "agg" / "host"
    cursor(home, GOOD, "/my-project")
    storage = CursorProvider(base_dir=home)._workspace_storage
    for name in ("a", "z"):
        write(storage / name / "workspace.json", damage)
    _projects, sessions = discover_all(aggregation_root=tmp_path / "agg")
    assert list(sessions) == ["host::/my-project"]


@pytest.mark.parametrize("data", [
    b'{"id": 5, "directory": "/a"}', b'{"id": "x", "directory": ["/a"]}',
    b'{"id": "x", "directory": "/a", "title": 5}', HUGE, DEEP])
def test_unexpected_opencode_file_costs_only_itself(tmp_path, data):
    sessions = tmp_path / "agg/host/.local/share/opencode/storage/session/x"
    write(sessions / "a.json", data)
    write(sessions / "good.json", json.dumps({"id": GOOD, "directory": "/good"}).encode())
    write(sessions / "z.json", data)
    _projects, found = discover_all(aggregation_root=tmp_path / "agg")
    assert GOOD in {s.id for group in found.values() for s in group}


def test_a_changed_record_keeps_its_own_bad_bytes(tmp_path):
    file = claude(tmp_path, BAD, "/old")
    file.write_bytes(b'{"cwd": "/old", "x": "caf\xc3\xa9 \xff \\ud83d"}\n')
    assert ClaudeProvider(base_dir=tmp_path).move_project("/old", "/new").success
    file = tmp_path / ".claude/projects" / encode_claude_path("/new") / file.name
    assert file.read_bytes() == b'{"cwd": "/new", "x": "caf\xc3\xa9 \xff \\ud83d"}\n'


def test_deleting_a_session_keeps_bad_bytes_of_another(tmp_path):
    file = claude(tmp_path, BAD, "/p")
    other = b'{"sessionId": "%s", "x": "\xff"}\r\n' % GOOD.encode()
    file.write_bytes(file.read_bytes() + other)
    provider = ClaudeProvider(base_dir=tmp_path)
    (session,) = [s for s in provider.get_sessions(next(provider.discover_projects())[0]) if s.id == BAD]
    provider.delete_session(session)
    assert file.read_bytes() == other


def test_damaged_transcripts_can_be_read_and_searched(tmp_path):
    home = tmp_path / "agg" / "host"
    for make in (claude, codex, pi, copilot, agy):
        file = make(home, BAD, "/p")
        file.write_bytes(b'{"x": "\xff"}\n' + file.read_bytes() if make not in (codex, pi)
                         else file.read_bytes() + b'{"x": "\xff"}\n')
    from sesh.cli import _provider_for_session
    _projects, sessions = discover_all(aggregation_root=tmp_path / "agg")
    found = [s for group in sessions.values() for s in group]
    assert len(found) == 5
    for session in found:
        messages = _provider_for_session(session, tmp_path / "agg").get_messages(session)
        assert [m.content for m in messages] == ["hello"], session.provider
    hits = ripgrep_search("hello", aggregation_root=tmp_path / "agg")
    assert {h.provider for h in hits} == {s.provider for s in found}


def test_an_unexpected_failure_costs_one_project_and_is_reported(capsys):
    class FooProvider:
        host = "mac"

        def discover_projects(self):
            yield from [("/a", "a"), ("/b", "b")]
            raise RuntimeError("broken listing")

        def get_sessions(self, path, cache=None):
            if path == "/a":
                raise ValueError("broken file")
            return seen

    from datetime import datetime, timezone

    from sesh.models import Provider, SessionMeta
    seen = [SessionMeta(id="s", project_path="/b", provider=Provider.PI, summary="",
                        timestamp=datetime.now(timezone.utc))]
    _projects, sessions = _run_discovery([FooProvider()], None)
    assert sessions == {"mac::/b": seen}
    assert capsys.readouterr().err.splitlines() == [
        "sesh: could not list Foo sessions in /a on mac: ValueError: broken file",
        "sesh: could not list Foo sessions on mac: RuntimeError: broken listing"]

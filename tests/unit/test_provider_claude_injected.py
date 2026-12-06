"""Injected request messages (Claude ``api-request-blob``) as hidden records."""

from __future__ import annotations

from pathlib import Path

from sesh.models import Provider, filter_messages
from sesh.providers import claude
from sesh.providers.claude_requests import RequestLog
from tests.helpers import make_session, write_jsonl

SID = "s"


def _ts(second: int) -> str:
    return f"2026-01-01T00:00:{second:02d}Z"


def _record(rtype: str, uuid: str, parent: str | None, content, second: int, **extra) -> dict:
    return {"type": rtype, "uuid": uuid, "parentUuid": parent, "sessionId": SID,
            "timestamp": _ts(second), "message": {"role": rtype, "content": content}, **extra}


def _blob(digest: str, role: str, content) -> dict:
    return {"type": "api-request-blob", "sessionId": SID, "hash": digest,
            "message": {"role": role, "content": content}}


def _request(rid: str, second: int, tail: list[str], base: str | None = None, keep: int = 0) -> dict:
    req = {"type": "api-request", "sessionId": SID, "id": rid, "timestamp": _ts(second),
           "keep": keep, "tail": tail}
    if base is not None:
        req["base"] = base
    return req


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _load(tmp_path: Path, records: list[dict]):
    path = tmp_path / f"{SID}.jsonl"
    write_jsonl(path, records)
    session = make_session(id=SID, provider=Provider.CLAUDE, source_path=str(path))
    return claude.ClaudeProvider().get_messages(session)


def _rows(messages) -> list[tuple[str, bool, str]]:
    return [(m.role, m.is_system, m.content) for m in messages]


def test_reminders_precede_the_prompt_and_system_messages_follow_it(tmp_path: Path) -> None:
    messages = _load(tmp_path, [
        _record("user", "u1", None, "hello", 1),
        # As sent: reminder blocks in front of the typed prompt (which differs
        # from the record by a trailing newline), then a system message.
        _blob("h-user", "user", [_text("<system-reminder>ctx</system-reminder>"), _text("hello\n")]),
        _blob("h-env", "system", [_text("# Environment")]),
        _request("r1", 2, ["h-user", "h-env"]),
        _record("assistant", "a1", "u1", [_text("hi")], 3, requestRef="r1"),
        _blob("h-nudge", "system", [_text("say something")]),
        _request("r2", 4, ["h-a1", "h-nudge"], base="r1", keep=2),
        _record("assistant", "a2", "a1", [_text("more")], 5, requestRef="r2"),
    ])
    assert _rows(messages) == [
        ("user", True, "<system-reminder>ctx</system-reminder>"),
        ("user", False, "hello"),
        ("system", True, "# Environment"),
        ("assistant", False, "hi"),
        ("system", True, "say something"),
        ("assistant", False, "more"),
    ]
    assert [m.content for m in filter_messages(messages)] == ["hello", "hi", "more"]
    # The reminder takes the prompt's time; the rest the request's.
    assert [m.timestamp.second for m in messages] == [1, 1, 2, 3, 4, 5]


def test_text_the_transcript_already_shows_is_not_repeated(tmp_path: Path) -> None:
    command = "<command-name>/review</command-name>\n<command-args>x</command-args>"
    messages = _load(tmp_path, [
        _record("user", "u0", None, "<local-command-caveat>c</local-command-caveat>", 1, isMeta=True),
        _record("user", "u1", "u0", command, 2),
        _record("user", "u2", "u1", "expansion", 3, isMeta=True),
        _blob("h", "user", [
            _text("<local-command-caveat>c</local-command-caveat>\n"),
            _text(command + "\n"),
            _text("expansion"),
        ]),
        _request("r1", 4, ["h"]),
    ])
    assert [m.content for m in messages] == [
        "<local-command-caveat>c</local-command-caveat>", "/review x", "expansion",
    ]


def test_assistant_and_non_text_blobs_are_ignored(tmp_path: Path) -> None:
    messages = _load(tmp_path, [
        _record("user", "u1", None, "hello", 1),
        _blob("h-a", "assistant", [_text("wire copy of a response")]),
        _blob("h-t", "user", [{"type": "tool_result", "tool_use_id": "t", "content": "out"}]),
        _blob("h-unsent", "system", [_text("never referenced")]),
        _request("r1", 2, ["h-a", "h-t"]),
    ])
    assert [m.content for m in messages] == ["hello"]


def test_message_sent_only_on_a_rewound_branch_is_dropped(tmp_path: Path) -> None:
    messages = _load(tmp_path, [
        _record("user", "root", None, "root", 1),
        _blob("h-kept", "system", [_text("kept context")]),
        _request("r1", 2, ["h-root", "h-kept"]),
        _record("assistant", "root-a", "root", [_text("first")], 3, requestRef="r1"),
        _record("user", "old", "root-a", "old", 4),
        _blob("h-old", "system", [_text("old branch only")]),
        _request("r2", 5, ["h-a", "h-u", "h-old"], base="r1", keep=2),
        _record("assistant", "old-a", "old", [_text("old answer")], 6, requestRef="r2"),
        # Rewind to root-a: the new request keeps r1's messages, not r2's tail.
        _record("user", "new", "root-a", "new", 7),
        _request("r3", 8, ["h-a", "h-u2"], base="r1", keep=2),
        _record("assistant", "new-a", "new", [_text("new answer")], 9, requestRef="r3"),
        {"type": "last-prompt", "sessionId": SID, "leafUuid": "new-a"},
    ])
    assert [m.content for m in messages] == [
        "root", "kept context", "first", "new", "new answer",
    ]


def test_message_first_sent_on_a_rewound_branch_but_still_in_context_stays() -> None:
    log = RequestLog()
    for entry in [
        _blob("h-sys", "system", [_text("still in context")]),
        _request("r1", 1, ["h-u", "h-sys"]),
        _request("r2", 2, ["h-a"], base="r1", keep=2),
    ]:
        assert log.add(entry)
    assert [m.texts for m in log.injected(abandoned={"r1"})] == [["still in context"]]
    assert log.injected(abandoned={"r1", "r2"}) == []


def test_request_log_tolerates_malformed_records() -> None:
    log = RequestLog()
    for entry in [
        {"type": "api-request", "id": 3, "tail": []},
        {"type": "api-request", "id": "r0", "tail": "nope"},
        {"type": "api-request-blob", "hash": "h", "message": "nope"},
        {"type": "api-request-blob", "hash": "h2", "message": {"role": "system", "content": 5}},
        {"type": "api-request", "id": "r1", "tail": ["h2", 7, "h3"], "base": "missing", "keep": 4},
        _blob("h3", "system", "plain string content"),
    ]:
        assert log.add(entry)
    assert not log.add({"type": "user"})
    # r1's base chain is broken, but its own tail still counts.
    assert [(m.role, m.texts, m.timestamp) for m in log.injected()] == [
        ("system", ["plain string content"], None),
    ]


def test_injected_message_without_a_request_timestamp_has_none(tmp_path: Path) -> None:
    messages = _load(tmp_path, [
        _record("user", "u1", None, "hello", 1),
        _blob("h", "system", [_text("# Environment")]),
        {"type": "api-request", "sessionId": SID, "id": "r1", "tail": ["h"]},
    ])
    assert [(m.content, m.timestamp is None) for m in messages] == [
        ("# Environment", True), ("hello", False),
    ]

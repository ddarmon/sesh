"""System prompts recorded by provider CLIs surface as leading hidden records."""

from __future__ import annotations

from pathlib import Path

from sesh import export, search
from sesh.models import (
    SYSTEM_PROMPT_LABEL,
    Provider,
    filter_messages,
    system_prompt_message,
)
from sesh.providers import claude, codex, pi
from sesh.providers.copilot import CopilotProvider
from sesh.transcript_view import normalize_message
from tests.helpers import (
    make_message,
    make_session,
    write_copilot_events,
    write_jsonl,
    write_workspace_yaml,
)


def _prompts(messages) -> list[str]:
    return [m.content for m in messages if m.label == SYSTEM_PROMPT_LABEL]


def _assert_hidden_prompt(message, text: str) -> None:
    assert (message.role, message.label, message.is_system, message.content_type) == (
        "system", SYSTEM_PROMPT_LABEL, True, "text",
    )
    assert message.content == text


# --- Claude ---


def _shape(second: int, system, tools=()) -> dict:
    return {"type": "api-request-shape", "sessionId": "s", "shapeHash": f"h{second}",
            "timestamp": f"2026-01-01T00:00:{second:02d}Z", "version": "2.1.337",
            "shape": {"system": system, "tools": list(tools)}}


def _claude_record(rtype: str, uuid: str, parent: str | None, content, second: int) -> dict:
    return {"type": rtype, "uuid": uuid, "parentUuid": parent, "sessionId": "s",
            "timestamp": f"2026-01-01T00:00:{second:02d}Z",
            "message": {"role": rtype, "content": content}}


def _claude_messages(tmp_path: Path, records: list[dict]):
    path = tmp_path / "s.jsonl"
    write_jsonl(path, records)
    session = make_session(id="s", provider=Provider.CLAUDE, source_path=str(path))
    return claude.ClaudeProvider().get_messages(session)


def test_claude_system_prompt_leads_despite_later_timestamp(tmp_path: Path) -> None:
    messages = _claude_messages(tmp_path, [
        _claude_record("user", "u1", None, "hello", 1),
        _shape(2, [{"type": "text", "text": "You are Claude Code."},
                   {"type": "text", "text": "Be brief."}],
               tools=[{"name": "Bash", "description": "run"}]),
        {"type": "api-request-blob", "sessionId": "s", "hash": "x",
         "message": {"role": "system", "content": [{"type": "text", "text": "blob"}]}},
        _claude_record("assistant", "a1", "u1", [{"type": "text", "text": "hi"}], 3),
    ])
    assert [m.content for m in messages] == ["You are Claude Code.\n\nBe brief.", "hello", "hi"]
    _assert_hidden_prompt(messages[0], "You are Claude Code.\n\nBe brief.")
    assert [m.content for m in filter_messages(messages)] == ["hello", "hi"]


def test_claude_repeated_shape_shows_once_and_a_changed_prompt_sorts_in(tmp_path: Path) -> None:
    messages = _claude_messages(tmp_path, [
        _claude_record("user", "u1", None, "hello", 1),
        _shape(2, [{"type": "text", "text": "prompt A"}]),
        _claude_record("assistant", "a1", "u1", [{"type": "text", "text": "hi"}], 3),
        # Same system text, different tools: not a new prompt.
        _shape(4, [{"type": "text", "text": "prompt A"}], tools=[{"name": "Read"}]),
        _claude_record("user", "u2", "a1", "again", 5),
        _shape(6, [{"type": "text", "text": "prompt B"}]),
        _claude_record("assistant", "a2", "u2", [{"type": "text", "text": "ok"}], 7),
    ])
    assert [m.content for m in messages] == [
        "prompt A", "hello", "hi", "again", "prompt B", "ok",
    ]


def test_claude_session_without_shape_records_has_no_prompt(tmp_path: Path) -> None:
    messages = _claude_messages(tmp_path, [
        _claude_record("user", "u1", None, "hello", 1),
        _shape(2, []),
        {"type": "api-request-shape", "sessionId": "s", "shape": "garbage"},
    ])
    assert _prompts(messages) == []


def test_claude_shape_of_another_session_is_ignored(tmp_path: Path) -> None:
    other = _shape(2, [{"type": "text", "text": "not mine"}])
    other["sessionId"] = "other"
    messages = _claude_messages(tmp_path, [
        _claude_record("user", "u1", None, "hello", 1), other,
    ])
    assert _prompts(messages) == []


# --- Codex ---


def _codex_messages(tmp_path: Path, entries: list[dict]):
    path = tmp_path / "rollout.jsonl"
    write_jsonl(path, entries)
    session = make_session(id="c", provider=Provider.CODEX, source_path=str(path))
    return codex.CodexProvider().get_messages(session)


def _codex_meta(**payload) -> dict:
    return {"type": "session_meta", "timestamp": "2026-01-01T00:00:00Z",
            "payload": {"id": "c", "cwd": "/repo", **payload}}


USER_EVENT = {"type": "event_msg", "timestamp": "2026-01-01T00:00:02Z",
              "payload": {"type": "user_message", "message": "ask"}}


def test_codex_base_instructions_and_developer_messages_are_hidden(tmp_path: Path) -> None:
    messages = _codex_messages(tmp_path, [
        _codex_meta(base_instructions={"text": "You are Codex.", "provenance": "x"}),
        # Codex repeats the system prompt as its first developer message.
        {"type": "response_item", "timestamp": "2026-01-01T00:00:01Z",
         "payload": {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "You are Codex."}]}},
        {"type": "response_item", "timestamp": "2026-01-01T00:00:01Z",
         "payload": {"type": "additional_tools", "role": "developer", "tools": [{"name": "t"}]}},
        {"type": "response_item", "timestamp": "2026-01-01T00:00:01Z",
         "payload": {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "<permissions>ro</permissions>"}]}},
        {"type": "response_item", "timestamp": "2026-01-01T00:00:01Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "<environment_context/>"}]}},
        USER_EVENT,
    ])
    assert [(m.role, m.label, m.is_system, m.content) for m in messages] == [
        ("system", SYSTEM_PROMPT_LABEL, True, "You are Codex."),
        ("developer", None, True, "<permissions>ro</permissions>"),
        ("user", None, False, "ask"),
    ]
    assert [m.content for m in filter_messages(messages)] == ["ask"]


def test_codex_legacy_instructions_string(tmp_path: Path) -> None:
    messages = _codex_messages(tmp_path, [_codex_meta(instructions="Old prompt."), USER_EVENT])
    assert _prompts(messages) == ["Old prompt."]


def test_codex_header_without_instructions_has_no_prompt(tmp_path: Path) -> None:
    messages = _codex_messages(tmp_path, [_codex_meta(), USER_EVENT])
    assert [m.content for m in messages] == ["ask"]


def test_codex_rollback_keeps_the_system_prompt(tmp_path: Path) -> None:
    messages = _codex_messages(tmp_path, [
        _codex_meta(base_instructions={"text": "You are Codex."}),
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "1"}},
        {"type": "response_item", "timestamp": "2026-01-01T00:00:01Z",
         "payload": {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "injected"}]}},
        USER_EVENT,
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "1"}},
        {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}},
    ])
    assert [m.content for m in messages] == ["You are Codex."]


def test_codex_only_the_first_header_supplies_the_prompt(tmp_path: Path) -> None:
    messages = _codex_messages(tmp_path, [
        _codex_meta(base_instructions={"text": "first"}),
        _codex_meta(base_instructions={"text": "copied"}),
        USER_EVENT,
    ])
    assert _prompts(messages) == ["first"]


# --- Copilot ---


def _copilot_event(etype: str, data: dict, ts: str) -> dict:
    return {"type": etype, "data": data, "id": "e", "timestamp": ts, "parentId": None}


def test_copilot_system_message_shows_once_until_it_changes(tmp_copilot_dir: Path) -> None:
    s_dir = tmp_copilot_dir / "s1"
    write_workspace_yaml(s_dir / "workspace.yaml", {"id": "s1", "cwd": "/repo"})
    write_copilot_events(s_dir / "events.jsonl", [
        _copilot_event("system.message", {"role": "system", "content": "You are Copilot."},
                       "2026-01-01T00:00:00Z"),
        _copilot_event("user.message", {"content": "hello"}, "2026-01-01T00:00:01Z"),
        _copilot_event("system.message", {"role": "system", "content": "You are Copilot."},
                       "2026-01-01T00:00:02Z"),
        _copilot_event("system.message", {"role": "system", "content": "Changed."},
                       "2026-01-01T00:00:03Z"),
    ])
    session = make_session(id="s1", provider=Provider.COPILOT, source_path=str(s_dir))
    messages = CopilotProvider().get_messages(session)
    assert [m.content for m in messages] == ["You are Copilot.", "hello", "Changed."]
    _assert_hidden_prompt(messages[0], "You are Copilot.")
    _assert_hidden_prompt(messages[2], "Changed.")


# --- pi ---


def test_pi_system_message_sections_are_joined(tmp_pi_dir: Path) -> None:
    path = tmp_pi_dir / pi.encode_pi_path("/repo") / "2026-01-01T00-00-00Z_p.jsonl"
    write_jsonl(path, [
        {"type": "session", "id": "p", "cwd": "/repo", "timestamp": "2026-01-01T00:00:00Z"},
        # As pi writes it: the prompt record follows the first user message.
        {"type": "message", "id": "m0", "parentId": None, "timestamp": "2026-01-01T00:00:01Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]}},
        {"type": "message", "id": "m1", "parentId": "m0", "timestamp": "2026-01-01T00:00:02Z",
         "message": {"role": "system", "content": "",
                     "sections": {"preamble": "You are pi.", "rules": "<rules>r</rules>"},
                     "toolsAdded": [{"name": "read", "description": "Read a file"}]}},
    ])
    session = make_session(id="p", provider=Provider.PI, source_path=str(path))
    messages = pi.PiProvider().get_messages(session)
    assert [m.content for m in messages] == ["You are pi.\n\n<rules>r</rules>", "hello"]
    _assert_hidden_prompt(messages[0], "You are pi.\n\n<rules>r</rules>")


# --- Rendering, JSON, search ---


def test_hidden_label_names_the_system_prompt() -> None:
    prompt = system_prompt_message("You are X.")
    assert normalize_message(prompt)[:2] == ("hidden", "Hidden · system prompt")
    assert "### Hidden · system prompt" in "\n".join(export._md_message_lines(prompt))
    assert export._message_display_dict(prompt)["label"] == "Hidden · system prompt"
    # Other hidden records keep their role as the label.
    injected = make_message(role="developer", content="x", is_system=True)
    assert normalize_message(injected)[1].startswith("Hidden · developer")


def test_search_never_matches_the_system_prompt() -> None:
    texts = search._message_texts([
        system_prompt_message("You are X."),
        make_message(role="user", content="real text"),
    ])
    assert texts == ["real text"]

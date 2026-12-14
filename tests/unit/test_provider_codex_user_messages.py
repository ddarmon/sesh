"""Codex prompts recorded as completed UserMessage items."""

import pytest

from sesh import search
from sesh.models import Provider
from sesh.providers.codex import CodexProvider
from tests.helpers import make_session, write_jsonl


def _event(kind, **fields):
    return {"type": "event_msg", "payload": {"type": kind, **fields}}


def _completed(*parts):
    return _event("item_completed", item={"type": "UserMessage", "content": list(parts)})


def _check(tmp_path, entries, expected):
    path = tmp_path / "rollout.jsonl"
    write_jsonl(path, [
        {"type": "session_meta", "payload": {"id": "session", "cwd": "/repo"}},
        *entries,
    ])
    provider = CodexProvider()
    session = make_session(id="session", provider=Provider.CODEX, source_path=str(path))
    messages = provider.get_messages(session)
    assert [(m.role, m.content) for m in messages] == expected
    data = provider._parse_session_file(path)
    assert data["message_count"] == len(expected)
    prompt = next((text for role, text in expected if role == "user"), "Codex Session")
    assert data["summary"] == prompt[:80] + ("..." if len(prompt) > 80 else "")


def test_completed_prompt_in_transcript_metadata_and_search(tmp_path):
    prompt = "Check " + "x" * 80
    event = _completed(
        {"type": "local_image", "path": "/private/image.png"},
        {"type": "text", "text": prompt},
        {"type": "text", "text": "and explain"},
    )
    entries = [
        {"type": "response_item", "payload": {"role": "user", "content": [
            {"type": "input_text", "text": "# AGENTS.md instructions"},
        ]}},
        {"type": "response_item", "payload": {"role": "user", "content": [
            {"type": "input_text", "text": prompt},
        ]}},
        event,
        {"type": "response_item", "payload": {"role": "assistant", "content": [
            {"type": "output_text", "text": "Done"},
        ]}},
    ]
    text = prompt + "\nand explain"
    _check(tmp_path, entries, [("user", text), ("assistant", "Done")])
    assert search._entry_texts(event) == [text]
    assert search._entry_texts(entries[0]) == search._entry_texts(entries[1]) == []


@pytest.mark.parametrize("reverse", [False, True])
def test_only_pair_duplicate_formats_within_a_turn(tmp_path, reverse):
    old = _event("user_message", message="again")
    new = _completed({"type": "text", "text": "again"})
    pair = [new, old] if reverse else [old, new]
    _check(tmp_path, [
        _event("task_started"), *pair, _event("task_complete"),
        _event("task_started"), new, new, _event("task_complete"),
        _event("task_started"), old,
    ], [("user", "again")] * 4)


def test_distinct_client_ids_preserve_identical_prompts(tmp_path):
    old = _event("user_message", client_id="one", message="repeat")
    new = _completed({"type": "text", "text": "repeat"})
    new["payload"]["item"]["client_id"] = "two"
    _check(tmp_path, [old, new], [("user", "repeat")] * 2)


def test_rollback_and_malformed_items(tmp_path):
    ignored = [
        _event("item_completed", item=None),
        _event("item_completed", item={"type": "UserMessage", "content": None}),
        _event("item_completed", item={"type": "AgentMessage", "text": "reply"}),
        _completed(None, {"type": "text", "text": 1}, {"type": "image", "url": "data:"}),
    ]
    assert all(search._entry_texts(entry) == [] for entry in ignored)
    entries = [
        _event("task_started"), _completed({"type": "text", "text": "discard"}),
        _event("task_complete"), *ignored, _event("thread_rolled_back", num_turns=1),
    ]
    _check(tmp_path, entries, [])
    _check(tmp_path, [*entries, _event("user_message", message="keep"),
                      _completed({"type": "text", "text": "more"})],
           [("user", "keep"), ("user", "more")])

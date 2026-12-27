"""``sesh export --batch``: many sessions in one run."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from sesh import cli
from sesh.models import SubagentMeta, filter_messages
from tests.helpers import make_message

MESSAGES = [
    make_message(role="system", content="prompt", is_system=True),
    make_message(role="user", content="question"),
    make_message(role="user", content="injected", is_system=True),
    make_message(role="assistant", content="hm", content_type="thinking", thinking="hm"),
    make_message(role="assistant", content="", content_type="tool_use", tool_name="shell",
                 tool_input='{"a": 1}', tool_output="kept on the call"),
    make_message(role="tool", content="", content_type="tool_result", tool_output="big"),
    make_message(role="assistant", content="answer"),
]


def row(sid, provider="codex", host=None, source=None):
    return dict(id=sid, provider=provider, host=host, project_path="/p", model="m",
                summary="s", timestamp="2026-12-23T00:00:00+00:00", source_path=source)


@pytest.fixture
def store(monkeypatch, tmp_path):
    """Two hosts. ``built`` lists each provider object made."""
    monkeypatch.delenv("SESH_AGGREGATION_ROOT", raising=False)
    first, second = tmp_path / "1.jsonl", tmp_path / "2.jsonl"
    alias = tmp_path / "alias.jsonl"
    for file in (first, second):
        file.write_text("")
    alias.symlink_to(first)
    rows = [
        row("a", host="x"), row("b", host="x"), row("a", host="y"),
        row("split", host="x", source=str(first)),
        row("split", host="x", source=str(alias)),
        row("split", host="x", source=str(second)),
        row("bad", host="x"), row("bad-agent", host="x"),
        row("gone", host="x", source=str(tmp_path / "gone.jsonl")),
    ]
    built = []

    class Provider:
        def __init__(self, host):
            built.append(host)

        def get_messages(self, session):
            if session.id == "bad":
                raise ValueError("broken file")
            return MESSAGES

        def load_subagents(self, session):
            if session.id == "bad-agent":
                raise OSError("broken agent")
            return [(SubagentMeta("child", "f"), MESSAGES)] if session.id == "a" else []

    monkeypatch.setattr(cli, "_refresh_index", lambda *a, **k: {"sessions": rows})
    monkeypatch.setattr(cli, "_provider_for_session", lambda s, root: Provider(s.host))
    return rows, built


def run(monkeypatch, capsys, requests, *flags):
    text = requests if isinstance(requests, str) else "".join(json.dumps(r) + "\n" for r in requests)
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    monkeypatch.setattr(sys, "argv", ["sesh", "export", "--batch", *flags])
    cli.main()
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def kinds(messages):
    return [m["content_type"] for m in messages]


def test_order_hosts_and_reused_providers(store, monkeypatch, capsys):
    _, built = store
    out = run(monkeypatch, capsys, [
        dict(provider="codex", id="b"), dict(provider="codex", id="a", host="y"),
        dict(provider="codex", id="b"), dict(provider="codex", id="a"),
    ])
    assert [(r["id"], r["host"]) for r in out] == [("b", "x"), ("a", "y"), ("a", "x"), ("a", "y")]
    assert built == ["x", "y"]
    record = out[1]
    assert record["format"] == 1 and record["provider"] == "codex"
    assert record["project_path"] == "/p" and record["model"] == "m"
    assert record["timestamp"] == "2026-12-23T00:00:00+00:00"
    assert [m["content"] for m in record["messages"]] == ["question", "answer"]
    assert [a["agent_id"] for a in record["subagents"]] == ["child"]
    assert len(record["subagents"][0]["messages"]) == 2
    assert "subagents" not in out[0]


def test_rows_of_sesh_sessions_are_accepted(store, monkeypatch, capsys):
    rows, _ = store
    out = run(monkeypatch, capsys, rows[:3])
    assert [(r["id"], r["host"]) for r in out] == [("a", "x"), ("b", "x"), ("a", "y")]


def test_each_stored_copy_gets_one_line(store, monkeypatch, capsys):
    out = run(monkeypatch, capsys, [dict(provider="codex", id="split")])
    assert len(out) == 2 and all("messages" in r for r in out)


def test_one_bad_session_does_not_stop_the_rest(store, monkeypatch, capsys):
    out = run(monkeypatch, capsys, [
        dict(provider="codex", id=i) for i in ("bad", "gone", "none", "bad-agent", "b")
    ] + [dict(provider="codex", id="a", host="z")])
    errors = [r.get("error") for r in out]
    assert errors[0] == "ValueError: broken file"
    assert "no longer exists" in errors[1]
    assert errors[2] == errors[5] == "session not found"
    assert out[5]["host"] == "z" and "messages" not in out[0]
    assert errors[3] is None and out[3]["subagents_error"] == "OSError: broken agent"
    assert errors[4] is None and len(out[4]["messages"]) == 2
    assert out[0]["project_path"] == "/p" and out[0]["summary"] == "s"  # which copy failed


def test_content_flags_apply_to_subagents_too(store, monkeypatch, capsys):
    ask = [dict(provider="codex", id="a", host="x")]
    calls = run(monkeypatch, capsys, ask, "--include-tool-calls")[0]
    for messages in (calls["messages"], calls["subagents"][0]["messages"]):
        assert kinds(messages) == ["text", "tool_use", "text"]
        assert messages[1]["tool_input"] == '{"a": 1}' and "tool_output" not in messages[1]
    assert MESSAGES[4].tool_output  # filtered copies, not the provider's own
    both = run(monkeypatch, capsys, ask, "--include-tools", "--include-tool-calls")[0]["messages"]
    assert kinds(both) == ["text", "tool_use", "tool_result", "text"]
    assert both[1]["tool_output"] == "kept on the call"
    assert len(run(monkeypatch, capsys, ask, "--full", "--include-hidden")[0]["messages"]) == 7
    assert "subagents" not in run(monkeypatch, capsys, ask, "--no-agents")[0]
    mine = run(monkeypatch, capsys, ask, "--summary")[0]
    assert [m["content"] for m in mine["messages"]] == ["question"] and "subagents" not in mine


@pytest.mark.parametrize("line", ["not json", "[]", '"a"', '{"id": "a"}', '{"provider": "codex"}',
                                  '{"provider": "codex", "id": 1}',
                                  '{"provider": "codex", "id": "a", "host": 1}'])
def test_a_malformed_line_fails_before_any_output(store, monkeypatch, capsys, line):
    with pytest.raises(SystemExit) as stop:
        run(monkeypatch, capsys, '{"provider": "codex", "id": "a"}\n\n' + line + "\n")
    captured = capsys.readouterr()
    assert stop.value.code == 1 and captured.out == "" and "line 3" in captured.err


@pytest.mark.parametrize("flags", [["a"], ["--file", "f"], ["--provider", "pi"], ["-o", "f"],
                                   ["--format", "md"], ["--format", "html"],
                                   ["--summary", "--full"], ["--summary", "--include-tool-calls"]])
def test_conflicting_options_are_refused(store, monkeypatch, capsys, flags):
    with pytest.raises(SystemExit) as stop:
        run(monkeypatch, capsys, [dict(provider="codex", id="a")], *flags)
    assert stop.value.code == 1 and "cannot be combined" in capsys.readouterr().err


def test_empty_input_and_terminal(store, monkeypatch, capsys):
    assert run(monkeypatch, capsys, "\n", "--format", "json") == []
    monkeypatch.setattr(cli, "_read_batch_requests", lambda stream: pytest.fail("would hang"))

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr(sys, "argv", ["sesh", "export", "--batch"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "standard input" in capsys.readouterr().err


def test_single_export_takes_the_new_flags(store, monkeypatch, capsys):
    def export(*flags):
        monkeypatch.setattr(sys, "argv", ["sesh", "export", "a", *flags])
        cli.main()
        return capsys.readouterr().out

    assert export().startswith("#")  # Markdown stays the default
    calls = json.loads(export("--format", "json", "--include-tool-calls"))
    assert kinds(calls["messages"]) == kinds(calls["subagents"][0]["messages"]) == ["text", "tool_use", "text"]
    mine = json.loads(export("--format", "json", "--summary"))
    assert [m["content"] for m in mine["messages"]] == ["question"] and "subagents" not in mine


def test_reader_that_stops_early_gets_no_traceback(tmp_path):
    ask = "".join(json.dumps(dict(provider="codex", id=str(n) * 40)) + "\n" for n in range(20000))
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "XDG_CACHE_HOME": str(tmp_path / "c"),
           "PYTHONPATH": str(Path(cli.__file__).parents[1])}
    process = subprocess.Popen([sys.executable, "-m", "sesh.cli", "export", "--batch"], env=env,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.stdin.write(ask.encode())
    process.stdin.close()
    first = json.loads(process.stdout.readline())
    process.stdout.close()
    assert first["error"] == "session not found"
    assert process.wait(20) == 1 and process.stderr.read() == b""


def test_line_format(store, monkeypatch, capsys):
    """Other programs read these fields: see BATCH_FORMAT before changing them."""
    line = run(monkeypatch, capsys, [dict(provider="codex", id="a", host="x")],
               "--full", "--include-hidden")[0]
    assert set(line) == {"format", "provider", "id", "host", "project_path", "summary",
                         "model", "timestamp", "messages", "subagents"}
    assert set(line["subagents"][0]) == {
        "agent_id", "description", "agent_type", "workflow_id", "is_fork", "tool_use_id",
        "message_count", "output_tokens", "messages"}
    basic = {"role", "content", "content_type", "timestamp", "tool_name"}
    assert [set(m) - basic for m in line["messages"]] == [
        {"hidden"}, set(), {"hidden"}, {"thinking"}, {"tool_input", "tool_output"},
        {"tool_output"}, set()]
    assert all(basic <= set(m) for m in line["messages"])


def test_input_that_is_not_text(store, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff\n"), encoding="utf-8"))
    monkeypatch.setattr(sys, "argv", ["sesh", "export", "--batch"])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    captured = capsys.readouterr()
    assert stop.value.code == 1 and captured.out == "" and "not valid text" in captured.err


def test_tool_calls_filter_leaves_other_kinds_alone():
    assert kinds_of(filter_messages(MESSAGES)) == ["text", "text"]
    assert kinds_of(filter_messages(MESSAGES, include_tool_calls=True)) == ["text", "tool_use", "text"]


def kinds_of(messages):
    return [m.content_type for m in messages]

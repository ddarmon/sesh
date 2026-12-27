import argparse
import json
import os
from types import SimpleNamespace

import pytest

from sesh import cli


@pytest.fixture
def panel(tmp_path, monkeypatch):
    root = tmp_path / "panel"
    monkeypatch.setenv("SESH_PANEL_HOME", str(root))
    config = tmp_path / "config.toml"
    config.write_text(f'group_mirror = "{tmp_path}/mirror"')
    monkeypatch.setenv("SESH_PANEL_CONFIG", str(config))
    members = {"pi": "p", "codex": "x", "agy": "gone"}
    group = dict(version=1, id="p", lead="pi", members=members)
    for folder in ("groups", "conversations", "locks", "work/p/pi/files"):
        (root / folder).mkdir(parents=True)
    (tmp_path / "mirror").mkdir()
    for folder in (root / "groups", tmp_path / "mirror"):
        (folder / "p.json").write_text(json.dumps(group))
    state = root / "conversations/p.json"
    state.write_text(json.dumps(dict(id="p", sessions=members, rounds=[])))

    def row(sid, provider):
        return dict(id=sid, provider=provider, project_path="/here", summary=sid,
                    timestamp="2026-12-23T00:00:00+00:00")

    index = {"sessions": [row("p", "pi"), row("x", "codex"), row("solo", "pi")]}
    monkeypatch.setattr(cli, "_refresh_index", lambda *a, **k: index)
    removed = []

    class Fake:
        def delete_session(self, session):
            removed.append(session.id)

    monkeypatch.setattr("sesh.providers.pi.PiProvider", Fake)
    monkeypatch.setattr("sesh.providers.codex.CodexProvider", Fake)
    monkeypatch.setattr("sesh.viewcache.remove_view", lambda _id: None)
    return root, state, removed


def run(sid, **options):
    base = dict(session_id=sid, provider=None, force=True, dry_run=False,
                history=False, session_only=False, aggregation_root=None)
    cli.cmd_delete(argparse.Namespace(**{**base, **options}))


def paths(root):
    return [root / "groups/p.json", root / "conversations/p.json",
            root / "work/p", root.parent / "mirror/p.json"]


@pytest.mark.parametrize("member", ["p", "x"])
def test_any_member_deletes_the_panel(panel, capsys, member):
    root, _, removed = panel
    run(member)
    assert removed == ["x", "p"]
    assert not any(p.exists() for p in paths(root))
    out = json.loads(capsys.readouterr().out)["deleted_panel"]
    assert out["panel_id"] == "p" and out["skipped"] == ["agy"]


def test_dry_run_and_session_only(panel, capsys):
    root, _, removed = panel
    run("p", dry_run=True)
    assert "would_delete_panel" in capsys.readouterr().out
    assert removed == []
    run("p", session_only=True)
    run("solo")
    assert removed == ["p", "solo"]
    assert all(p.exists() for p in paths(root))


@pytest.mark.parametrize("answer", ["n", "y"])
def test_prompt_names_the_panel(panel, monkeypatch, answer):
    root, _, removed = panel
    prompts = []
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda text: prompts.append(text) or answer)
    if answer == "n":
        with pytest.raises(SystemExit):
            run("p", force=False)
        assert removed == []
    else:
        run("p", force=False)
        assert removed == ["x", "p"]
    assert "whole panel" in prompts[0] and "codex" in prompts[0]


def test_busy_panel_is_kept(panel, capsys):
    root, state, removed = panel
    doc = json.loads(state.read_text())
    doc["rounds"] = [{"running": os.getpid()}]
    state.write_text(json.dumps(doc))
    with pytest.raises(SystemExit):
        run("p")
    assert removed == [] and all(p.exists() for p in paths(root))
    assert "busy" in capsys.readouterr().err


@pytest.mark.parametrize("ending", ["released", "never", "ctrl-c"])
def test_a_loaded_codex_member_is_waited_for_before_anything_is_deleted(
    panel, monkeypatch, capsys, ending
):
    from sesh.providers.codex_store import CodexSessionLoaded

    root, _, removed = panel
    now = [0]

    def loaded():
        return ending != "released" or now[0] < 3

    class Loaded(CodexSessionLoaded):
        def still_loaded(self):
            return loaded()

    class FakeCodex:
        def delete_session(self, session):
            if loaded():
                raise Loaded("Codex still has this session loaded.", root, [session.id])
            removed.append(session.id)

    def sleep(seconds):
        assert removed == []
        if ending == "ctrl-c":
            raise KeyboardInterrupt
        now[0] += seconds

    monkeypatch.setattr("sesh.providers.codex.CodexProvider", FakeCodex)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    if ending == "released":
        run("p")
        assert removed == ["x", "p"]
        return
    with pytest.raises(SystemExit) as exc:
        run("p")
    assert exc.value.code == 1
    assert removed == [] and all(p.exists() for p in paths(root))
    expected = "Nothing was deleted" if ending == "ctrl-c" else "Sessions deleted: none"
    assert expected in capsys.readouterr().err

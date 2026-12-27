import argparse
import fcntl
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sesh import cli


@pytest.fixture
def panel(tmp_path, monkeypatch):
    pytest.importorskip("tomllib")  # sesh reads the config below with it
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

    # Codex can split one session over several files, each with an index row.
    index = {"sessions": [row("p", "pi"), row("x", "codex"), row("x", "codex"), row("solo", "pi")]}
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


@pytest.mark.parametrize("sid", ["x", "last"])
def test_provider_deletes_only_that_session(panel, capsys, sid):
    root, _, removed = panel
    run(sid, provider="codex", dry_run=True)
    captured = capsys.readouterr()
    assert json.loads(captured.out)["would_delete"]["session_id"] == "x"
    assert "keeps the rest of the panel" in captured.err and removed == []
    run(sid, provider="codex")
    captured = capsys.readouterr()
    assert json.loads(captured.out)["deleted"]["session_id"] == "x"
    assert "sesh delete x\n" in captured.err  # not 'last', which can be another session
    assert removed == ["x"]
    assert all(p.exists() for p in paths(root))


def test_provider_prompt_says_the_panel_stays(panel, monkeypatch):
    prompts = []
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda text: prompts.append(text) or "n")
    with pytest.raises(SystemExit):
        run("x", provider="codex", force=False)
    assert "keeps the rest of the panel" in prompts[0] and panel[2] == []


def test_provider_says_nothing_about_panels_outside_one(panel, capsys):
    run("solo", provider="pi")
    assert panel[2] == ["solo"] and "panel" not in capsys.readouterr().err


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


def _refused(panel, capsys, reason, **options):
    root, _, removed = panel
    with pytest.raises(SystemExit) as exc:
        run("p", **options)
    assert exc.value.code == 1 and removed == []
    assert all(p.exists() for p in paths(root)[:3])
    assert reason in capsys.readouterr().err


def test_a_panel_sesh_panel_has_locked_is_kept(panel, capsys):
    with open(panel[0] / "locks/p.state", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _refused(panel, capsys, "Panel is in use")


def test_a_round_whose_process_died_does_not_block(panel):
    root, state, removed = panel
    done = subprocess.Popen([sys.executable, "-c", ""])
    done.wait()
    doc = json.loads(state.read_text())
    doc["rounds"] = [{"running": done.pid}]
    state.write_text(json.dumps(doc))
    run("p")
    assert removed == ["x", "p"]


def test_a_different_mirror_copy_is_kept(panel, capsys):
    mirror = panel[0].parent / "mirror/p.json"
    mirror.write_text(json.dumps({**json.loads(mirror.read_text()), "lead": "codex"}))
    _refused(panel, capsys, "Mirror differs")
    assert mirror.exists()


def test_two_sessions_for_one_member_are_refused(panel, monkeypatch, capsys):
    index = cli._refresh_index()
    index["sessions"].append(dict(index["sessions"][0]))
    _refused(panel, capsys, "Ambiguous panel member")


def test_an_unsafe_panel_id_is_refused(panel, capsys):
    root = panel[0]
    doc = json.loads((root / "groups/p.json").read_text())
    (root / "groups/..x.json").write_text(json.dumps({**doc, "id": "..x"}))
    (root / "groups/p.json").rename(root / "groups/p.bak")
    with pytest.raises(SystemExit):
        run("p")
    assert panel[2] == []
    assert "Panel not deleted" in capsys.readouterr().err


def test_a_member_added_during_the_prompt_stops_the_delete(panel, monkeypatch, capsys):
    manifest = panel[0] / "groups/p.json"

    def answer(_text):
        doc = json.loads(manifest.read_text())
        doc["members"]["claude"] = "new"
        manifest.write_text(json.dumps(doc))
        return "y"

    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", answer)
    _refused(panel, capsys, "Panel changed. Run the command again", force=False)


def test_python_3_10_refuses_only_if_there_is_a_config(panel, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "tomllib", None)
    _refused(panel, capsys, "needs Python 3.11")
    os.unlink(os.environ["SESH_PANEL_CONFIG"])
    run("p")
    assert panel[2] == ["x", "p"]


def test_force_names_every_session_first_and_history_covers_them(panel, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "_delete_history",
                        lambda provider, item, dry_run: calls.append((item.id, dry_run)) or {})
    run("x", history=True)
    assert calls == [("x", False), ("p", False)]
    assert "Deleting the whole panel p: pi p, codex x" in capsys.readouterr().err


def test_ctrl_c_between_members_says_what_is_gone(panel, monkeypatch, capsys):
    root, _, removed = panel

    class Interrupted:
        def delete_session(self, session):
            raise KeyboardInterrupt

    monkeypatch.setattr("sesh.providers.pi.PiProvider", Interrupted)
    with pytest.raises(SystemExit):
        run("p")
    assert "interrupted. Sessions deleted: codex" in capsys.readouterr().err
    assert all(p.exists() for p in paths(root))  # so it can be retried


def test_files_that_cannot_be_removed_are_named(panel, capsys):
    root = panel[0]
    stuck = root / "work/p/pi"
    stuck.chmod(0o500)
    try:
        with pytest.raises(SystemExit):
            run("p")
    finally:
        stuck.chmod(0o700)
    err = capsys.readouterr().err
    assert "must be removed by hand" in err and str(root / "work/p") in err
    assert [p.exists() for p in paths(root)] == [False, False, True, False]

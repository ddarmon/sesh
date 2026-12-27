import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from sesh.app import SeshApp
from sesh.models import Provider, SessionMeta


@pytest.mark.parametrize(
    "mode",
    ["success", "cancel", "changed", "busy", "loaded", "failure", "aggregate"],
)
def test_delete_panel(tmp_path, monkeypatch, mode):
    pytest.importorskip("tomllib")  # sesh reads the config below with it
    monkeypatch.setenv("SESH_PANEL_HOME", str(tmp_path))
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'group_mirror = "{tmp_path}/mirror"')
    monkeypatch.setenv("SESH_PANEL_CONFIG", str(cfg))
    members = {"pi": "p", "codex": "x"}
    info = dict(version=1, id="p", lead="pi", members=members)
    for directory in ("groups", "conversations", "locks", "mirror"):
        (tmp_path / directory).mkdir()
    files = [
        tmp_path / folder / "p.json" for folder in ("groups", "mirror", "conversations")
    ]
    for file in files[:2]:
        file.write_text(json.dumps(info))
    state = dict(id="p", sessions=members, rounds=[])
    files[2].write_text(json.dumps(state))
    now = datetime.now(timezone.utc)
    a = SessionMeta("p", "here", Provider.PI, "a", now)
    b = SessionMeta("x", "there", Provider.CODEX, "b", now)
    other = SessionMeta("p", "there", Provider.CODEX, "other", now)
    app = SeshApp(aggregation_root=tmp_path if mode == "aggregate" else None)
    app.sessions = {"here": [a], "there": [b, other]}
    app._panel_badges = {(None, "pi", "p"): 2}
    app.query_one = lambda *args: SimpleNamespace(
        cursor_node=SimpleNamespace(data=a), value=""
    )
    app._populate_tree = lambda **kw: None
    status, removed, dialog = [], [], []
    app.push_screen = lambda *args: dialog.extend(args)
    app._set_status = status.append

    def remove(item, history):
        assert not history
        if item == {"loaded": b, "failure": a}.get(mode):
            raise OSError("failure")
        removed.append(item)
        return ""

    app._remove_session = remove
    app.action_delete_session()
    if mode == "aggregate":
        assert not dialog
    else:
        screen, confirm = dialog
        assert "codex" in screen.panel and "pi" in screen.panel
        if mode == "changed":
            state["sessions"]["agy"] = "z"
        if mode == "busy":
            import os

            state["rounds"] = [{"running": os.getpid()}]
        files[2].write_text(json.dumps(state))
        confirm(mode != "cancel")
    assert removed == (
        [b, a] if mode == "success" else [b] if mode == "failure" else []
    )
    assert all(f.exists() == (mode != "success") for f in files)

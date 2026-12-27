from datetime import datetime, timezone
import json

import pytest

from sesh import cli
from sesh.cache import _session_to_dict
from sesh.panels import collapse, memberships, tree_rows
from sesh.models import Provider, SearchResult, SessionMeta
from tests.helpers import make_session


def test_grouping_after_filter_and_ranked_hits(tmp_path):
    folder = tmp_path / "a/.pi/agent/sesh-panel-groups"
    folder.mkdir(parents=True)
    (folder/"broken.json").write_text("{")
    (folder/"p.json").write_text(json.dumps(dict(id="p", version=1, lead="pi",
                                                 members={"pi":"p","codex":"x"})))
    groups = memberships(tmp_path)
    rows = [dict(provider="codex", id="x", host="a", timestamp="2"),
            dict(provider="pi", id="p", host="a", timestamp="1"),
            dict(provider="pi", id="p", host="b", timestamp="3")]
    got = collapse(rows, groups)
    assert len(got) == 2 and got[0]["id"] == "p" and got[0]["timestamp"] == "2"
    assert got[0]["panel_matches"] == ["codex","pi"]
    assert got[1] == rows[2]
    assert collapse(rows, groups, ranked=True)[0]["id"] == "x"
    assert collapse(rows[:1], groups)[0]["id"] == "x"
    assert rows[1]["timestamp"] == "1"
    now = datetime.now(timezone.utc)
    a = SessionMeta("p", "here", Provider.PI, "user", now, host="a")
    b = SessionMeta("x", "there", Provider.CODEX, "peer", now, host="a")
    tree, badges = tree_rows({"here":[a],"there":[b]}, groups)
    assert tree == {"here":[a],"there":[]}
    assert badges == {("a","pi","p"):2}


@pytest.fixture
def one_panel(tmp_path, monkeypatch):
    monkeypatch.setenv("SESH_PANEL_HOME", str(tmp_path / "panel"))
    (tmp_path / "panel/groups").mkdir(parents=True)
    (tmp_path / "panel/groups/g.json").write_text(json.dumps(
        dict(id="g", version=1, lead="pi", members={"pi": "p", "codex": "x"})))
    return [make_session(id=sid, provider=provider)
            for sid, provider in (("x", Provider.CODEX), ("p", Provider.PI), ("solo", Provider.PI))]


def test_sessions_and_search_output(one_panel, monkeypatch, capsys):
    index = {"sessions": [_session_to_dict(s) for s in one_panel]}
    monkeypatch.setattr(cli, "_require_index", lambda *a, **k: index)
    monkeypatch.setattr(cli, "_refresh_index", lambda *a, **k: index)
    hits = [SearchResult(session_id=s.id, project_path="/p", provider=s.provider,
                         matched_line="needle", file_path="/f", timestamp=s.timestamp) for s in one_panel]
    monkeypatch.setattr("sesh.search.search_sessions", lambda *a, **k: hits)

    def rows(*argv):
        monkeypatch.setattr("sys.argv", ["sesh", *argv])
        cli.main()
        return json.loads(capsys.readouterr().out)

    for command, first in ((["sessions"], "p"), (["search", "needle"], "x")):
        got = rows(*command)
        assert [r["id"] for r in got] == [first, "solo"]
        assert got[0]["panel_id"] == "g" and got[0]["panel_members"] == {"pi": "p", "codex": "x"}
        assert "panel_id" not in got[1]
        plain = rows(*command, "--ungrouped")
        assert [r["id"] for r in plain] == ["x", "p", "solo"]
        assert not any("panel_id" in r for r in plain)


def test_a_split_codex_session_counts_once(one_panel):
    x, p, _ = one_panel
    _, badges = tree_rows({"here": [x, x, p]}, memberships())
    assert badges == {(None, "pi", "p"): 2}

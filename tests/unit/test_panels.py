from datetime import datetime, timezone
import json

from sesh.panels import collapse, memberships, tree_rows
from sesh.models import Provider, SessionMeta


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

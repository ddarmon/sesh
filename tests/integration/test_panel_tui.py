"""Panels in the running TUI: grouping, the search list, bookmarks, the dialog."""
from __future__ import annotations

import json

import pytest

from sesh.app import ConfirmDeleteScreen, SeshApp, SessionTree
from sesh.models import Project, Provider, SearchResult
from tests.helpers import make_session

pytestmark = pytest.mark.integration


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SESH_PANEL_HOME", str(tmp_path))
    (tmp_path / "groups").mkdir()
    (tmp_path / "groups/g.json").write_text(json.dumps(
        dict(id="g", version=1, lead="pi", members={"pi": "p", "codex": "x", "agy": "gone"})))
    monkeypatch.setattr("sesh.app.load_bookmarks", lambda: {("codex", "x")})
    monkeypatch.setattr("sesh.app.save_bookmarks", lambda _: None)
    app = SeshApp()
    app._load_from_index = lambda: False
    app._discover_all = lambda: None
    app.sessions = {"/p": [make_session(id="p", provider=Provider.PI, project_path="/p"),
                           make_session(id="x", provider=Provider.CODEX, project_path="/p")]}
    app.projects = {"/p": Project(path="/p", display_name="p", providers={Provider.PI, Provider.CODEX},
                                  session_count=2)}
    return app


def _rows(app):
    """(section, session id, label) of every session in the tree."""
    out = []

    def walk(node, section):
        for child in node.children:
            if child.data is not None and hasattr(child.data, "summary"):
                out.append((section, child.data.id, str(child.label)))
            walk(child, section or str(child.label))

    walk(app.query_one("#session-tree", SessionTree).root, "")
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["date", "timeline"])
async def test_g_toggles_grouping_and_bookmarked_members_stay_listed(app, sort):
    app.sort_index = app.sort_options.index(sort)
    async with app.run_test() as pilot:
        app._populate_tree()
        app.query_one("#session-tree", SessionTree).focus()
        await pilot.pause()

        def split():
            rows = _rows(app)
            marked = [r for r in rows if "Bookmarks" in r[0]]
            return [r[1] for r in marked], [r for r in rows if r not in marked]

        marked, rest = split()
        assert marked == ["x"]
        assert [r[1] for r in rest] == ["p"] and "Panel ×2" in rest[0][2]
        await pilot.press("g")
        marked, rest = split()
        assert marked == ["x"]
        assert sorted(r[1] for r in rest) == ["p", "x"]
        assert not any("Panel" in r[2] for r in rest)


@pytest.mark.asyncio
async def test_search_shows_a_panel_once(app):
    hits = [SearchResult(session_id=sid, project_path="/p", provider=provider, matched_line="needle",
                         file_path="/f") for sid, provider in (("x", Provider.CODEX), ("p", Provider.PI))]
    async with app.run_test():
        for grouped, count in ((True, 1), (False, 2)):
            app._group_panels = grouped
            app._show_search_results(hits, "needle")
            root = app.query_one("#session-tree", SessionTree).root
            assert len(root.children[0].children) == count


@pytest.mark.asyncio
async def test_the_whole_warning_is_on_screen(app):
    async with app.run_test(size=(100, 32)) as pilot:
        app._populate_tree()
        app._confirm_panel_delete(app.sessions["/p"][0])
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDeleteScreen)
        label = app.screen.query_one("#confirm-panel")
        region = label.region
        shown = " ".join(
            " ".join("".join(seg.text for seg in strip)[region.x:region.right]
                     for strip in app.screen._compositor.render_strips()[region.y:region.bottom]).split()
        )
        for text in ("panel work folders", "Cannot be undone.", "Unindexed, skipped: agy", "Press r first"):
            assert text in shown
        assert app.screen.query_one("#confirm-yes").region.bottom < 32

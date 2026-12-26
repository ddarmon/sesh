"""A search that failed must not look like one that found nothing."""

from __future__ import annotations

import sys

import pytest

from sesh import cli, search


@pytest.mark.parametrize("command", [["search", "x"], ["clean", "x", "--force"]])
def test_failed_search_exits_nonzero(command, monkeypatch, capsys) -> None:
    def _fail(*_a, **_k):
        raise search.SearchError("rg broke")

    monkeypatch.setattr(search, "ripgrep_search", _fail)
    monkeypatch.setattr(cli, "_refresh_index", lambda args: {"sessions": []})
    monkeypatch.setattr(cli, "_build_cwd_lookup", lambda: {})
    monkeypatch.setattr(sys, "argv", ["sesh", *command])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "rg broke" in captured.err

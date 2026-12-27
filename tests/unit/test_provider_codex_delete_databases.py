"""Deleting a Codex session also clears the copy in Codex's databases."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from sesh import cli
from sesh.cache import _session_to_dict
from sesh.models import Provider, SearchResult
from sesh.providers import codex_store
from sesh.providers.codex import CodexProvider
from sesh.providers.codex_store import CodexStoreError
from tests.helpers import make_session, write_jsonl

# A stand-in for `codex delete --force ID`. Like the real one (0.180.0) it
# unlinks the rollout BEFORE it touches the databases, and it does not reach
# turn metadata. $FAIL lists ids whose database step fails.
FAKE = """#!{python}
import os, pathlib, sqlite3, sys
home = pathlib.Path(os.environ["CODEX_HOME"])
with open(home / "calls", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
assert sys.argv[1:3] == ["delete", "--force"]
sid = sys.argv[3]
for pattern in ("sessions/**/*-" + sid + ".jsonl", "sessions/**/*-" + sid + "_*.jsonl"):
    for path in home.glob(pattern):
        path.unlink()
if sid in {fail!r}:
    sys.exit("Error: database is locked")
for name, table, column in (("state_5", "threads", "id"), ("thread_history_1", "thread_items", "thread_id"),
                            ("logs_2", "logs", "thread_id")):
    if name in {skip!r} or not (home / (name + ".sqlite")).exists():
        continue
    conn = sqlite3.connect(home / (name + ".sqlite"))
    conn.execute(f"delete from {{table}} where {{column}} = ?", (sid,))
    conn.commit()
sys.exit({code})
"""


def _db(path: Path, *statements: str) -> None:
    conn = sqlite3.connect(path)
    for statement in statements:
        conn.execute(statement)
    conn.commit()
    conn.close()


def _rows(path: Path, query: str) -> list:
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute(query)]
    finally:
        conn.close()


@pytest.fixture
def home(tmp_codex_dir: Path) -> Path:
    home = tmp_codex_dir.parent
    for sid, source in (("s1", "cli"), ("kid", {"subagent": {"other": "guardian"}}), ("s2", "cli")):
        write_jsonl(tmp_codex_dir / "2026" / f"rollout-{sid}.jsonl", [{
            "type": "session_meta", "timestamp": "2026-12-01T00:00:00Z",
            "payload": {"id": sid, "session_id": "s1" if sid == "kid" else sid, "cwd": "/p", "source": source},
        }])
    _db(home / "state_5.sqlite", "create table threads (id text)",
        "insert into threads values ('s1'), ('kid'), ('s2')")
    _db(home / "thread_history_1.sqlite", "create table thread_items (thread_id text, item_json text)",
        "insert into thread_items values ('s1', 'secret'), ('kid', 'secret'), ('s2', 'mentions s1')")
    _db(home / "logs_2.sqlite", "create table logs (thread_id text)", "insert into logs values ('s1'), ('s2')")
    _db(home / "turn_metadata_1.sqlite", "create table turns (id integer primary key, rollout text)",
        "create table facts (turn integer, payload blob)",
        "insert into turns values (1, 's1'), (2, 's2')", "insert into facts values (1, 'secret'), (2, 'kept')")
    return home


@pytest.fixture
def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.setattr(codex_store, "BUSY_TIMEOUT", 0.1)

    def install(fail=(), skip=(), code=0) -> None:
        script = bin_dir / "codex"
        script.write_text(FAKE.format(python=sys.executable, fail=tuple(fail), skip=tuple(skip), code=code))
        script.chmod(0o755)

    return install


def _delete(home: Path) -> None:
    CodexProvider().delete_session(make_session(
        id="s1", provider=Provider.CODEX, source_path=str(home / "sessions" / "2026" / "rollout-s1.jsonl")))


def _rollouts(home: Path) -> list[str]:
    return sorted(p.stem.removeprefix("rollout-") for p in (home / "sessions").rglob("*.jsonl"))


def _calls(home: Path) -> list[str]:
    path = home / "calls"
    return [line.split()[-1] for line in path.read_text().splitlines()] if path.exists() else []


def _assert_only_s2_left(home: Path, history: Path | None = None) -> None:
    assert _rollouts(home) == ["s2"]
    assert _rows(home / "state_5.sqlite", "select id from threads") == ["s2"]
    assert _rows(history or home / "thread_history_1.sqlite", "select thread_id from thread_items") == ["s2"]
    assert _rows(home / "logs_2.sqlite", "select thread_id from logs") == ["s2"]
    assert _rows(home / "turn_metadata_1.sqlite", "select payload from facts") == ["kept"]
    assert _rows(home / "turn_metadata_1.sqlite", "select rollout from turns") == ["s2"]
    assert not list(home.glob("sesh-delete-*"))


def _assert_kept(home: Path) -> None:
    assert _rollouts(home) == ["kid", "s1", "s2"]
    assert not list(home.glob("sesh-delete-*"))


def test_clears_the_session_and_its_children_only(home, codex) -> None:
    codex()
    _delete(home)
    assert _calls(home) == ["kid", "s1"]
    _assert_only_s2_left(home)


def test_a_failed_exit_is_fine_when_nothing_is_left(home, codex) -> None:
    codex(code=1)
    _delete(home)
    _assert_only_s2_left(home)


@pytest.mark.parametrize("failing", ["kid", "s1"])
def test_a_failure_keeps_every_rollout_and_a_retry_finishes(home, codex, failing) -> None:
    codex(fail=[failing])
    with pytest.raises(CodexStoreError, match=f"{failing}.*database is locked"):
        _delete(home)
    _assert_kept(home)
    assert ("s1" in _calls(home)) is (failing == "s1")  # a failed child stops it

    codex()
    _delete(home)
    _assert_only_s2_left(home)


@pytest.mark.parametrize("database", ["state_5", "thread_history_1", "logs_2"])
def test_a_reported_success_is_checked_in_every_database(home, codex, database) -> None:
    codex(skip=[database])
    with pytest.raises(CodexStoreError, match="reported success"):
        _delete(home)
    _assert_kept(home)


def test_locked_turn_metadata_stops_before_codex_runs(home, codex) -> None:
    codex()
    lock = sqlite3.connect(home / "turn_metadata_1.sqlite")
    lock.execute("begin immediate")
    with pytest.raises(CodexStoreError, match="turn_metadata_1.*locked"):
        _delete(home)
    lock.close()
    assert _calls(home) == []
    _assert_kept(home)


@pytest.mark.parametrize("error", [OSError("no exec"), subprocess.TimeoutExpired("codex", 60)])
def test_a_command_that_does_not_run_or_finish(home, codex, monkeypatch, error) -> None:
    codex()

    def run(*args, **kwargs):
        (home / "sessions" / "2026" / "rollout-kid.jsonl").unlink()
        raise error

    monkeypatch.setattr(codex_store.subprocess, "run", run)
    with pytest.raises(CodexStoreError, match="no exec|timed out"):
        _delete(home)
    _assert_kept(home)


def test_ctrl_c_puts_the_rollouts_back(home, codex, monkeypatch) -> None:
    codex()

    def interrupted(command, home, sid):
        (home / "sessions" / "2026" / f"rollout-{sid}.jsonl").unlink()
        raise KeyboardInterrupt

    monkeypatch.setattr(codex_store, "_codex_delete", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _delete(home)
    _assert_kept(home)


def _set_aside_by_a_killed_delete(home: Path, *sids: str) -> None:
    done = subprocess.Popen([sys.executable, "-c", ""])
    done.wait()
    folder = home / f"sesh-delete-{done.pid}-x" / "sessions" / "2026"
    folder.mkdir(parents=True)
    for sid in sids:
        shutil.move(home / "sessions" / "2026" / f"rollout-{sid}.jsonl", folder)


@pytest.mark.parametrize("gone", [["kid"], ["kid", "s1"]])
def test_repeating_a_killed_delete_finishes_it(home, codex, gone) -> None:
    codex()
    _set_aside_by_a_killed_delete(home, *gone)
    _delete(home)
    _assert_only_s2_left(home)


def test_discovery_lists_a_session_whose_delete_was_killed(home, codex) -> None:
    _set_aside_by_a_killed_delete(home, "kid", "s1")
    provider = CodexProvider()
    assert [s.id for s in provider.get_sessions("/p") if s.id == "s1"] == ["s1"]
    _assert_kept(home)


def _refuse_moves(monkeypatch) -> None:
    def replace(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(codex_store.os, "replace", replace)


def test_discovery_warns_and_lists_the_rest_when_it_cannot_recover(home, codex, monkeypatch, capsys) -> None:
    _set_aside_by_a_killed_delete(home, "s1")
    _refuse_moves(monkeypatch)
    assert [s.id for s in CodexProvider().get_sessions("/p")] == ["s2"]
    assert "denied" in capsys.readouterr().err


def test_a_delete_stops_when_it_cannot_recover(home, codex, monkeypatch) -> None:
    codex()
    _set_aside_by_a_killed_delete(home, "kid")
    _refuse_moves(monkeypatch)
    with pytest.raises(CodexStoreError, match="denied"):
        _delete(home)
    assert _calls(home) == []
    assert _rollouts(home) == ["s1", "s2"]


def test_an_aggregated_home_is_not_written_to(home, codex) -> None:
    _set_aside_by_a_killed_delete(home, "s1")
    CodexProvider(base_dir=home.parent, host="laptop").get_sessions("/p")
    assert _rollouts(home) == ["kid", "s2"]


def test_a_file_another_sesh_already_put_back(home, codex, monkeypatch) -> None:
    _set_aside_by_a_killed_delete(home, "kid", "s1")
    real = os.replace

    def raced(source, target):
        real(source, target)
        raise FileNotFoundError(source)

    monkeypatch.setattr(codex_store.os, "replace", raced)
    codex_store.recover_rollouts(home)
    _assert_kept(home)


def test_a_provider_that_already_listed_sees_new_children(home, codex) -> None:
    codex()
    _set_aside_by_a_killed_delete(home, "kid")
    aside = next(home.glob("sesh-delete-*"))
    hidden = aside.rename(home / "hidden")
    provider = CodexProvider()
    session = next(s for s in provider.get_sessions("/p") if s.id == "s1")
    hidden.rename(aside)
    provider.delete_session(session)
    _assert_only_s2_left(home)


def test_only_an_exact_id_in_the_file_name_matches(home, codex) -> None:
    codex()
    folder = home / "sessions" / "2026"
    for name in ("rollout-s10", "rollout-xs1", "rollout-s1-s3", "rollout-t-s4_s1"):
        write_jsonl(folder / f"{name}.jsonl", [{}])
    assert [p.stem for p in codex_store.find_rollouts(home / "sessions", ["s1"])["s1"]] == ["rollout-s1"]
    _delete(home)
    assert _rollouts(home) == ["s1-s3", "s10", "s2", "t-s4_s1", "xs1"]


def test_a_running_delete_is_not_recovered(home, codex) -> None:
    folder = home / f"sesh-delete-{os.getpid()}-x"
    write_jsonl(folder / "sessions" / "2026" / "rollout-busy.jsonl", [{}])
    codex()
    _delete(home)
    assert _rollouts(home) == ["s2"]
    assert folder.exists()


def test_a_failure_to_put_back_names_the_folder(home, codex, monkeypatch) -> None:
    codex(fail=["kid"])
    monkeypatch.setattr(codex_store.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(CodexStoreError, match="denied.*They are in .*sesh-delete-"):
        _delete(home)
    assert list(home.glob("sesh-delete-*/sessions/2026/rollout-kid.jsonl"))


@pytest.fixture
def segmented(home: Path) -> Path:
    """s1 continues in a second file, whose rows Codex keeps under `seg`."""
    folder = home / "sessions" / "2026"
    shutil.copy(folder / "rollout-s1.jsonl", folder / "rollout-t2-s1_seg.jsonl")
    _db(home / "turn_metadata_1.sqlite", "insert into turns values (3, 'seg')",
        "insert into facts values (3, 'secret')")
    return home


def test_every_file_and_segment_of_a_session_goes(segmented, codex) -> None:
    codex()
    _delete(segmented)
    assert _calls(segmented) == ["kid", "s1"]
    _assert_only_s2_left(segmented)


def test_segment_rows_that_return_while_codex_runs_are_cleared(segmented, codex, monkeypatch) -> None:
    codex()
    real = codex_store._codex_delete

    def rewrites(command, home, sid):
        problem = real(command, home, sid)
        _db(home / "turn_metadata_1.sqlite", "insert or ignore into turns values (3, 'seg')")
        return problem

    monkeypatch.setattr(codex_store, "_codex_delete", rewrites)
    _delete(segmented)
    _assert_only_s2_left(segmented)


def test_a_failure_keeps_every_file_of_a_session(segmented, codex) -> None:
    codex(fail=["s1"])
    with pytest.raises(CodexStoreError):
        _delete(segmented)
    assert _rollouts(segmented) == ["kid", "s1", "s2", "t2-s1_seg"]


def test_text_left_under_a_segment_is_reported(segmented, codex) -> None:
    codex()
    _db(segmented / "thread_history_1.sqlite", "insert into thread_items values ('seg', 'secret')")
    with pytest.raises(CodexStoreError, match="still stored: seg in .*thread_history_1"):
        _delete(segmented)
    assert "t2-s1_seg" in _rollouts(segmented)


@pytest.mark.parametrize("open_id", ["s1", "kid"])
def test_a_session_open_in_codex_is_refused_untouched(home, codex, open_id) -> None:
    codex()
    (home / "thread-writer-locks").mkdir()
    with open(home / "thread-writer-locks" / f"{open_id}.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(CodexStoreError, match="Nothing was deleted"):
            _delete(home)
    assert _calls(home) == []
    _assert_kept(home)
    assert "s1" in _rows(home / "turn_metadata_1.sqlite", "select rollout from turns")
    _delete(home)  # closed: the stale lock file does not matter
    _assert_only_s2_left(home)


@pytest.fixture
def hold(home: Path):
    """``hold(id)`` takes a session's lock, as Codex's app-server does, and
    returns a function that lets go of it."""
    (home / "thread-writer-locks").mkdir()
    files = []

    def take(sid):
        held = open(home / "thread-writer-locks" / f"{sid}.lock", "w")
        files.append(held)
        fcntl.flock(held, fcntl.LOCK_EX)
        return lambda: fcntl.flock(held, fcntl.LOCK_UN)

    yield take
    for held in files:
        held.close()


@pytest.fixture
def clock(monkeypatch):
    """A clock that only ``sleep`` moves. ``clock.at[n]`` runs on the nth sleep."""
    fake = SimpleNamespace(now=0.0, at={})

    def sleep(seconds):
        fake.now += seconds
        assert fake.now < 500, "waited far past the limit"
        fake.at.get(int(fake.now), lambda: None)()

    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: fake.now, sleep=sleep))
    return fake


def _interrupt():
    raise KeyboardInterrupt


def _source(home: Path, sid: str) -> str:
    return str(home / "sessions" / "2026" / f"rollout-{sid}.jsonl")


@pytest.fixture
def sesh_delete(home, monkeypatch):
    index = {"sessions": [_session_to_dict(make_session(
        id="s1", provider=Provider.CODEX, source_path=_source(home, "s1")))]}
    monkeypatch.setattr(cli, "_refresh_index", lambda *a, **k: index)
    return lambda: cli.cmd_delete(Namespace(session_id="s1", provider=None, force=True, dry_run=False))


@pytest.fixture
def sesh_clean(home, monkeypatch):
    def run(*ids):
        hits = [SearchResult(session_id=sid, project_path="/p", provider=Provider.CODEX,
                             matched_line="needle", file_path=_source(home, sid)) for sid in ids]
        monkeypatch.setattr("sesh.search.ripgrep_search", lambda *a, **k: hits)
        monkeypatch.setattr(cli, "_build_cwd_lookup", lambda: {})
        cli.cmd_clean(Namespace(query="needle", force=True, dry_run=False))
    return run


@pytest.mark.parametrize("loaded_id", ["s1", "kid"])
def test_sesh_delete_waits_for_codex_to_let_go(home, codex, hold, clock, sesh_delete, capsys, loaded_id) -> None:
    codex()
    release = hold(loaded_id)
    clock.at[2] = lambda: _assert_kept(home)
    clock.at[3] = release
    sesh_delete()
    assert clock.now == 3
    _assert_only_s2_left(home)
    out = capsys.readouterr()
    assert json.loads(out.out)["deleted"]["session_id"] == "s1"
    assert out.err.count("Waiting up to 75 seconds") == 1


def test_sesh_delete_gives_up(home, codex, hold, clock, sesh_delete, capsys) -> None:
    codex()
    hold("s1")
    with pytest.raises(SystemExit) as exc:
        sesh_delete()
    assert (exc.value.code, clock.now) == (1, 75)
    out = capsys.readouterr()
    assert out.out == ""
    assert "Nothing was deleted" in out.err
    _assert_kept(home)
    assert _calls(home) == []


def test_ctrl_c_during_the_wait_deletes_nothing(home, codex, hold, clock, sesh_delete, capsys) -> None:
    codex()
    hold("s1")
    clock.at[2] = _interrupt
    with pytest.raises(SystemExit) as exc:
        sesh_delete()
    assert exc.value.code == 1
    assert "Cancelled. Nothing was deleted." in capsys.readouterr().err
    _assert_kept(home)
    assert _calls(home) == []


def test_sesh_clean_shares_one_wait(home, codex, hold, clock, sesh_clean, capsys) -> None:
    codex()
    hold("s1")
    hold("s2")
    sesh_clean("s1", "s2")
    assert clock.now == 75
    out = capsys.readouterr()
    assert [e["session_id"] for e in json.loads(out.out)["errors"]] == ["s1", "s2"]
    assert out.err.count("Waiting") == 1
    _assert_kept(home)


def test_sesh_clean_waits_then_deletes(home, codex, hold, clock, sesh_clean, capsys) -> None:
    codex()
    clock.at[3] = hold("s1")
    sesh_clean("s1")
    assert clock.now == 3
    assert json.loads(capsys.readouterr().out)["total"] == 1
    _assert_only_s2_left(home)


def test_ctrl_c_in_sesh_clean_reports_what_was_deleted(home, codex, hold, clock, sesh_clean, capsys) -> None:
    codex()
    hold("s1")
    clock.at[2] = _interrupt
    with pytest.raises(SystemExit) as exc:
        sesh_clean("s2", "s1")
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert [d["session_id"] for d in out["deleted"]] == ["s2"]
    assert out["cancelled"] is True
    assert _rollouts(home) == ["kid", "s1"]


def test_a_missing_command_keeps_the_session(home, codex) -> None:
    with pytest.raises(CodexStoreError, match="not on PATH"):
        _delete(home)
    _assert_kept(home)
    assert "s1" in _rows(home / "turn_metadata_1.sqlite", "select rollout from turns")


def test_spawned_children_known_only_to_the_database(home, codex) -> None:
    codex()
    _db(home / "state_5.sqlite", "create table thread_spawn_edges (parent_thread_id text, child_thread_id text)",
        "insert into thread_spawn_edges values ('s1', 'lost'), ('lost', 'deeper'), ('s2', 'other')",
        "insert into threads values ('lost'), ('deeper'), ('other')")
    _delete(home)
    assert _rows(home / "state_5.sqlite", "select id from threads") == ["s2", "other"]


def test_an_older_generation_is_cleared_too(home, codex) -> None:
    codex()
    shutil.copy(home / "state_5.sqlite", home / "state_4.sqlite")
    _delete(home)
    _assert_only_s2_left(home)
    assert _rows(home / "state_4.sqlite", "select id from threads") == ["s2"]


@pytest.mark.parametrize("how", ["env", "config"])
def test_databases_in_another_folder_are_found(home, codex, tmp_path, monkeypatch, how) -> None:
    codex()  # the stand-in looks only in CODEX_HOME, so the check must object
    moved = tmp_path / "moved"
    moved.mkdir()
    shutil.move(home / "thread_history_1.sqlite", moved)
    if how == "env":
        monkeypatch.setenv("CODEX_SQLITE_HOME", str(moved))
    else:
        pytest.importorskip("tomllib")
        (home / "config.toml").write_text(f'sqlite_home = "{moved}"\n')
    with pytest.raises(CodexStoreError, match="reported success"):
        _delete(home)
    _assert_kept(home)


def test_no_databases_start_no_process(home, codex) -> None:
    codex()
    for path in home.glob("*.sqlite"):
        path.unlink()
    _delete(home)
    assert _calls(home) == []
    assert _rollouts(home) == ["s2"]


@pytest.mark.parametrize("code", [0, 1])
def test_an_unknown_layout_goes_by_the_exit_status(home, codex, code) -> None:
    codex(skip=["state_5", "thread_history_1", "logs_2"], code=code)
    for path in home.glob("*.sqlite"):
        path.unlink()
    _db(home / "state_9.sqlite", "create table threads (key text)")
    if code:
        with pytest.raises(CodexStoreError, match="exit status 1"):
            _delete(home)
        _assert_kept(home)
    else:
        _delete(home)
        assert _calls(home) == ["kid", "s1"]
        assert _rollouts(home) == ["s2"]


def test_an_unreadable_database_raises(home, codex) -> None:
    codex()
    (home / "state_5.sqlite").write_bytes(b"not a database" * 100)
    with pytest.raises(CodexStoreError, match="state_5"):
        _delete(home)
    _assert_kept(home)

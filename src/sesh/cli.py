"""CLI entry point for sesh.

Provides JSON subcommands for programmatic access alongside the TUI.

All sesh.* imports are lazy (inside functions) so that ``sesh --help``
and argument parsing stay fast.  Only the stdlib modules needed by the
arg parser are imported at module level.

Workflow:
    sesh refresh          # discover sessions and build the index
    sesh projects         # list projects (from index)
    sesh sessions         # list sessions (from index)
    sesh stats            # aggregate session statistics (from index)
    sesh messages <id>    # read messages for a session
    sesh search <query>   # full-text search via ripgrep
    sesh bookmarks        # list bookmarked sessions
    sesh delete <id>      # delete a single session by ID
    sesh clean <query>    # delete sessions matching a query
    sesh                  # launch the TUI (default)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Provider string values accepted by every ``--provider`` argument. Defined as a
# plain tuple (not derived from the Provider enum) so parser construction stays
# free of provider-implementation imports; kept in sync with sesh.models.Provider.
PROVIDER_CHOICES = (
    "claude",
    "codex",
    "cursor",
    "copilot",
    "pi",
    "gemini",
    "opencode",
    "cline",
    "agy",
)


def _refuse_in_aggregation(args: argparse.Namespace, what: str) -> None:
    """Exit with an error if aggregation mode is active for a destructive op."""
    if _aggregation_root(args) is not None:
        print(
            f"{what} is disabled in aggregation mode. "
            "Run on the source host instead — aggregator changes would be "
            "overwritten by the next sync.",
            file=sys.stderr,
        )
        raise SystemExit(1)


def _refuse_bookmarks_in_aggregation(args: argparse.Namespace) -> None:
    """Exit with an error if bookmarks are requested in aggregation mode."""
    if _aggregation_root(args) is not None:
        print(
            "bookmarks are disabled in aggregation mode. "
            "Bookmarks are local-mode state and refer to sessions on this "
            "machine, not to the mirrored hosts.",
            file=sys.stderr,
        )
        raise SystemExit(1)


def _aggregation_root(args: argparse.Namespace | None = None) -> Path | None:
    """Return the active aggregation root, if any.

    --aggregation-root on the command line wins over SESH_AGGREGATION_ROOT.
    Returns a Path or None; never raises if the path doesn't exist (the
    underlying discovery just yields nothing).
    """
    if args is not None:
        explicit = getattr(args, "aggregation_root", None)
        if explicit:
            return Path(explicit)
    env = os.environ.get("SESH_AGGREGATION_ROOT")
    if env:
        return Path(env)
    return None


def _provider_for_session(session, agg_root: Path | None):
    """Build a provider instance pointed at the right base_dir for a session.

    In local mode (agg_root is None), constructs a default provider.
    In aggregation mode, points the provider at the right per-host subtree
    using session.host.
    """
    from sesh.models import Provider
    from sesh.providers.agy import AgyProvider
    from sesh.providers.claude import ClaudeProvider
    from sesh.providers.cline import ClineProvider
    from sesh.providers.codex import CodexProvider
    from sesh.providers.copilot import CopilotProvider
    from sesh.providers.cursor import CursorProvider
    from sesh.providers.gemini import GeminiProvider
    from sesh.providers.opencode import OpencodeProvider
    from sesh.providers.pi import PiProvider

    base_dir = None
    host = None
    if agg_root is not None and session.host:
        base_dir = agg_root / session.host
        host = session.host

    cls_map = {
        Provider.CLAUDE: ClaudeProvider,
        Provider.CODEX: CodexProvider,
        Provider.CURSOR: CursorProvider,
        Provider.COPILOT: CopilotProvider,
        Provider.PI: PiProvider,
        Provider.GEMINI: GeminiProvider,
        Provider.OPENCODE: OpencodeProvider,
        Provider.CLINE: ClineProvider,
        Provider.AGY: AgyProvider,
    }
    cls = cls_map.get(session.provider)
    if cls is None:
        return None
    # We don't need the cache for one-off message loads / deletes.
    return cls(base_dir=base_dir, host=host)


def _require_index(args: argparse.Namespace | None = None):
    """Load the index or exit with an error.

    In aggregation mode the index is rebuilt fresh on every call rather
    than read from disk — the on-disk index is owned by local mode.
    """
    from sesh.cache import load_index

    if _aggregation_root(args) is not None:
        return _refresh_index(args)

    index = load_index()
    if index is None:
        print("No index found. Run 'sesh refresh' first.", file=sys.stderr)
        raise SystemExit(1)
    return index


class _WaitCancelled(Exception):
    """Ctrl-C while waiting for Codex. The session waited for is untouched."""


def _patient_delete(limit: float | None = None, poll: float = 1.0):
    """Return ``delete(provider, session)``, which waits for Codex to let go.

    Codex keeps a session loaded for about a minute after it is closed, and
    the provider refuses to delete it until then. All deletes made through one
    returned function share one ``limit``, so a bulk delete that meets several
    loaded sessions waits once, not once for each. Ctrl-C during the wait, not
    during a delete, raises ``_WaitCancelled``.
    """
    from sesh.providers.codex_store import UNLOAD_DELAY, CodexSessionLoaded

    if limit is None:
        limit = UNLOAD_DELAY + 15
    deadline: float | None = None

    def delete(provider, session) -> None:
        nonlocal deadline
        while True:
            try:
                return provider.delete_session(session)
            except CodexSessionLoaded as exc:
                if deadline is None:
                    deadline = time.monotonic() + limit
                    print(
                        f"Codex still has session {session.id} loaded. It normally "
                        "lets go about a minute after you close it.\n"
                        f"Waiting up to {limit:.0f} seconds (Ctrl-C to cancel)...",
                        file=sys.stderr,
                        flush=True,
                    )
                try:
                    while True:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(poll)
                        if not exc.still_loaded():
                            break
                except KeyboardInterrupt:
                    raise _WaitCancelled from None

    return delete


def _confirm_destructive(message: str, *, force: bool) -> None:
    """Guard destructive commands behind TTY confirmation or --force."""
    if force:
        return
    if not sys.stdin.isatty():
        print(
            "Refusing to delete in non-interactive mode. "
            "Use --force to bypass confirmation.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    try:
        answer = input(f"{message} [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.", file=sys.stderr)
        raise SystemExit(1)
    if answer.strip().lower() not in ("y", "yes"):
        print("Aborted.", file=sys.stderr)
        raise SystemExit(1)


def _json_out(obj) -> None:
    """Print JSON to stdout."""
    json.dump(obj, sys.stdout, indent=2)
    print()


def _refresh_index(args: argparse.Namespace | None = None):
    """Run discovery, save the cache and index, and return the index dict.

    In aggregation mode the on-disk index (which is owned by local mode)
    is NOT overwritten — discovery results are returned in-memory only.
    """
    from sesh.cache import SessionCache, load_index, save_index

    from sesh.discovery import discover_all

    agg_root = _aggregation_root(args)
    cache = SessionCache()
    projects, sessions = discover_all(cache=cache, aggregation_root=agg_root)
    cache.save()
    if agg_root is None:
        save_index(projects, sessions)
        return load_index()
    return _build_in_memory_index(projects, sessions)


def _build_in_memory_index(projects, sessions) -> dict:
    """Return the same shape as load_index() without touching disk."""
    from sesh.cache import _session_to_dict

    proj_list = []
    for path, proj in sorted(projects.items()):
        proj_list.append({
            "path": proj.path,
            "display_name": proj.display_name,
            "providers": sorted(p.value for p in proj.providers),
            "session_count": proj.session_count,
            "latest_activity": proj.latest_activity.isoformat() if proj.latest_activity else None,
            "host": proj.host,
        })
    sess_list = []
    for path, sess in sessions.items():
        for s in sess:
            sess_list.append(_session_to_dict(s))
    return {
        "refreshed_at": datetime.now(tz=timezone.utc).isoformat(),
        "projects": proj_list,
        "sessions": sess_list,
    }


def cmd_refresh(args: argparse.Namespace) -> None:
    """Run full discovery and save the index.

    In aggregation mode the on-disk index (owned by local-mode runs) is NOT
    overwritten — discovery still runs and the source-file metadata cache is
    saved (its keys are absolute source paths, so it never collides with the
    local index), but ``save_index`` is skipped.
    """
    from sesh.cache import SessionCache, save_index
    from sesh.discovery import discover_all

    agg_root = _aggregation_root(args)
    cache = SessionCache()
    projects, sessions = discover_all(cache=cache, aggregation_root=agg_root)
    cache.save()
    if agg_root is None:
        save_index(projects, sessions)

    total_sessions = sum(len(s) for s in sessions.values())
    providers = set()
    for sess_list in sessions.values():
        for s in sess_list:
            providers.add(s.provider.value)

    summary = {
        "projects": len(projects),
        "sessions": total_sessions,
        "providers": sorted(providers),
        "refreshed_at": datetime.now(tz=timezone.utc).isoformat(),
    }
    _json_out(summary)


def cmd_doctor(args: argparse.Namespace) -> None:
    """Emit a read-only provider diagnostics report."""
    from sesh.diagnostics import format_diagnostics_text, run_diagnostics

    report = run_diagnostics(
        aggregation_root=_aggregation_root(args), provider=args.provider,
    )
    if args.human:
        print(format_diagnostics_text(report))
    else:
        _json_out(report)
    if args.strict and report["status"] != "ok":
        raise SystemExit(1)


def cmd_projects(args: argparse.Namespace) -> None:
    """List projects from the index."""
    index = _require_index(args)
    _json_out(index["projects"])


def cmd_sessions(args: argparse.Namespace) -> None:
    """List sessions from the index, with optional filters."""
    bookmarked_only = getattr(args, "bookmarked", False)
    if bookmarked_only:
        _refuse_bookmarks_in_aggregation(args)

    index = _require_index(args)
    sessions = index["sessions"]

    if args.project:
        sessions = [s for s in sessions if s["project_path"] == args.project]
    if args.provider:
        sessions = [s for s in sessions if s["provider"] == args.provider]

    since = getattr(args, "since", None)
    if since:
        since_dt = _parse_cli_timestamp(since, "--since")
        sessions = [s for s in sessions if _timestamp_sort_key(s) >= since_dt]
    until = getattr(args, "until", None)
    if until:
        until_dt = _parse_cli_timestamp(until, "--until")
        sessions = [s for s in sessions if _timestamp_sort_key(s) <= until_dt]

    if bookmarked_only:
        from sesh.bookmarks import load_bookmarks

        marked = load_bookmarks()
        sessions = [s for s in sessions if (s["provider"], s["id"]) in marked]

    if not getattr(args, "ungrouped", False):
        from sesh.panels import collapse, memberships
        sessions = collapse(sessions, memberships(_aggregation_root(args)))

    limit = getattr(args, "limit", None)
    if limit is not None:
        sessions = sorted(sessions, key=_timestamp_sort_key, reverse=True)
        sessions = sessions[: max(limit, 0)]

    # Strip source_path from output (internal detail)
    out = []
    for s in sessions:
        out.append({
            **{k: v for k, v in s.items() if k.startswith("panel_")},
            "id": s["id"],
            "project_path": s["project_path"],
            "provider": s["provider"],
            "summary": s["summary"],
            "timestamp": s["timestamp"],
            "message_count": s["message_count"],
            "model": s["model"],
            "input_tokens": s.get("input_tokens"),
            "output_tokens": s.get("output_tokens"),
            "cumulative_input_tokens": s.get("cumulative_input_tokens"),
            "host": s.get("host"),
            "subagent_count": s.get("subagent_count", 0),
            "empty": s.get("is_empty", False),
            "forked_from": s.get("forked_from"),
            "forked_at": s.get("forked_at"),
        })

    _json_out(out)


def cmd_stats(args: argparse.Namespace) -> None:
    """Aggregate session statistics from the index."""
    index = _require_index(args)
    sessions = index["sessions"]

    if args.project:
        sessions = [s for s in sessions if s["project_path"] == args.project]
    if args.provider:
        sessions = [s for s in sessions if s["provider"] == args.provider]

    def _parse_ts(s: dict) -> datetime | None:
        raw = s.get("timestamp")
        if not isinstance(raw, str):
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _new_bucket() -> dict:
        return {
            "sessions": 0,
            "sessions_with_tokens": 0,
            "output_tokens": 0,
            "cumulative_input_tokens": 0,
            "earliest": None,
            "latest": None,
            "_earliest_dt": None,
            "_latest_dt": None,
        }

    def _accumulate(bucket: dict, s: dict) -> None:
        bucket["sessions"] += 1

        output = s.get("output_tokens")
        cumulative = s.get("cumulative_input_tokens")
        if cumulative is None:
            # Many providers report only the last turn's context size.
            cumulative = s.get("input_tokens")
        if output is not None or cumulative is not None:
            bucket["sessions_with_tokens"] += 1
            bucket["output_tokens"] += output or 0
            bucket["cumulative_input_tokens"] += cumulative or 0

        ts = _parse_ts(s)
        if ts is not None:
            if bucket["_earliest_dt"] is None or ts < bucket["_earliest_dt"]:
                bucket["_earliest_dt"] = ts
                bucket["earliest"] = s["timestamp"]
            if bucket["_latest_dt"] is None or ts > bucket["_latest_dt"]:
                bucket["_latest_dt"] = ts
                bucket["latest"] = s["timestamp"]

    def _finalize(bucket: dict) -> dict:
        bucket.pop("_earliest_dt", None)
        bucket.pop("_latest_dt", None)
        return bucket

    totals = _new_bucket()
    by_provider: dict[str, dict] = {}
    # Keyed by (host, project_path) so identical paths on different hosts
    # stay separate in aggregation mode (matches the index's project key).
    by_project: dict[tuple[str | None, str], dict] = {}

    for s in sessions:
        _accumulate(totals, s)
        _accumulate(by_provider.setdefault(s["provider"], _new_bucket()), s)
        proj_key = (s.get("host"), s["project_path"])
        _accumulate(by_project.setdefault(proj_key, _new_bucket()), s)

    providers_out = [
        {"provider": name, **_finalize(by_provider[name])}
        for name in sorted(by_provider)
    ]
    projects_out = [
        {"project_path": path, "host": host, **_finalize(by_project[(host, path)])}
        for host, path in sorted(by_project, key=lambda k: (k[1], k[0] or ""))
    ]

    _json_out({
        "totals": _finalize(totals),
        "providers": providers_out,
        "projects": projects_out,
    })


def _load_session_messages(session_data: dict, args: argparse.Namespace | None = None):
    """Look up a session from index data and load its messages via the provider."""
    from sesh.cache import _dict_to_session

    session = _dict_to_session(session_data)
    agg_root = _aggregation_root(args)
    provider = _provider_for_session(session, agg_root)
    messages = provider.get_messages(session) if provider is not None else []
    return session, messages


def _load_transcript_file(file_arg: str):
    """Load a loose Claude ``.jsonl`` transcript into ``(SessionMeta, messages)``.

    Bypasses the session index entirely — used by ``view``/``export --file``
    for archived transcripts that live outside ``~/.claude/projects``. Errors
    exit with code 1 and a message on stderr, matching the house style.
    """
    from sesh.providers.claude import load_loose_session

    path = Path(os.path.abspath(os.path.expanduser(file_arg)))
    if not path.is_file():
        print(f"Transcript file not found: {path}", file=sys.stderr)
        raise SystemExit(1)
    if path.suffix != ".jsonl":
        print(f"Expected a .jsonl transcript file, got: {path}", file=sys.stderr)
        raise SystemExit(1)
    try:
        return load_loose_session(path)
    except ValueError as exc:
        print(f"No Claude transcript records found in {path} ({exc}).", file=sys.stderr)
        raise SystemExit(1)


def _resolve_export_source(args: argparse.Namespace):
    """Resolve ``(SessionMeta, messages)`` for view/export.

    Takes the loose-file path when ``--file`` is given (no index needed), else
    resolves the positional session ID against a freshly discovered index.
    """
    file_arg = getattr(args, "file", None)
    if file_arg:
        if args.session_id is not None:
            print("Give either a session ID or --file, not both.", file=sys.stderr)
            raise SystemExit(1)
        if getattr(args, "provider", None) not in (None, "claude"):
            print("--file currently supports only Claude transcripts.", file=sys.stderr)
            raise SystemExit(1)
        return _load_transcript_file(file_arg)

    if args.session_id is None:
        print("A session ID (or --file) is required.", file=sys.stderr)
        raise SystemExit(1)
    # Discover fresh (like delete/clean) so a just-created session — including
    # 'last' — is usable without a manual 'sesh refresh'. Discovery is
    # incremental via the on-disk cache.
    index = _refresh_index(args)
    matches = _resolve_session_matches(index, args.session_id, args.provider)
    return _load_session_messages(matches[0], args)


def _resolve_subagents(
    session, args, *, include_tools, include_thinking, include_hidden=False,
    include_tool_calls=False,
):
    """Discover and load provider-native sub-agent threads for view/export.

    Returns a list of ``(SubagentMeta, filtered interior messages)`` pairs, or
    an empty list for providers without a loader, when ``--no-agents`` is
    passed, or when the session has no sub-agents. The interior of each sub-agent gets the
    same tool/thinking/hidden filtering applied to the main thread — the collapsed
    block itself is shown regardless (sub-agents are turns, not tool calls).
    """
    from sesh.models import filter_messages

    if getattr(args, "no_agents", False):
        return []

    provider = _provider_for_session(session, _aggregation_root(args))
    if provider is None or not hasattr(provider, "load_subagents"):
        return []

    # A single broken agent file must never brick view/export of the parent
    # session: swallow a failure of the whole load, and guard each agent's
    # body so one bad file is skipped while the rest render (mirrors app.py).
    try:
        loaded = provider.load_subagents(session)
    except Exception:
        return []

    out = []
    for meta, interior in loaded:
        try:
            interior = filter_messages(
                interior,
                include_tools=include_tools,
                include_tool_calls=include_tool_calls,
                include_thinking=include_thinking,
                include_system=include_hidden,
            )
            out.append((meta, interior))
        except Exception:
            continue
    return out


def cmd_messages(args: argparse.Namespace) -> None:
    """Load and print messages for a session."""
    # Discover fresh (like view/delete/clean) so a just-created session —
    # including 'last' — is readable without a manual 'sesh refresh'.
    # Discovery is incremental via the on-disk cache.
    index = _refresh_index(args)

    # Find the session in the index ('last' = most recently active)
    matches = _resolve_session_matches(index, args.session_id, args.provider)

    from sesh.models import filter_messages

    _session, messages = _load_session_messages(matches[0], args)

    include_tools = getattr(args, "include_tools", False) or getattr(args, "full", False)
    include_thinking = getattr(args, "include_thinking", False) or getattr(args, "full", False)
    include_hidden = getattr(args, "include_hidden", False)

    # --summary: only user text messages
    if args.summary:
        messages = [m for m in messages if not m.is_system and m.role == "user" and m.content_type == "text"]
    else:
        messages = filter_messages(
            messages,
            include_tools=include_tools,
            include_thinking=include_thinking,
            include_system=include_hidden,
        )

    total = len(messages)

    # Apply offset and limit
    messages = messages[args.offset : args.offset + args.limit]

    out_messages = []
    for m in messages:
        entry = {
            "role": m.role,
            "content": m.content,
            "content_type": m.content_type,
            "timestamp": m.timestamp.isoformat() if m.timestamp else None,
        }
        if m.tool_name:
            entry["tool_name"] = m.tool_name
        if m.tool_input:
            entry["tool_input"] = m.tool_input
        if m.tool_output:
            entry["tool_output"] = m.tool_output
        if m.thinking:
            entry["thinking"] = m.thinking
        if m.is_system:
            entry["hidden"] = True
        if m.label:
            entry["label"] = m.label
        out_messages.append(entry)

    _json_out({
        "total": total,
        "offset": args.offset,
        "limit": args.limit,
        "messages": out_messages,
    })


def _build_cwd_lookup() -> dict[tuple[str, str], str] | None:
    """Build a (session_id, provider) → project_path lookup from the index."""
    from sesh.cache import load_index

    index = load_index()
    if not index:
        return None
    lookup: dict[tuple[str, str], str] = {}
    for s in index.get("sessions", []):
        sid = s.get("id", "")
        prov = s.get("provider", "")
        pp = s.get("project_path", "")
        if sid and prov and pp:
            lookup[(sid, prov)] = pp
    return lookup or None


def cmd_search(args: argparse.Namespace) -> None:
    """Search session titles and transcript text; ranked JSON results."""
    from sesh.cache import _dict_to_session
    from sesh.search import SearchError, search_sessions

    # Discover fresh (incremental) so titles and timestamps are current and a
    # just-created session is searchable without a manual ``sesh refresh``.
    index = _refresh_index(args)
    sessions = [_dict_to_session(s) for s in index.get("sessions", [])]
    cwd_lookup = {
        (s.id, s.provider.value): s.project_path
        for s in sessions
        if s.id and s.project_path
    }

    try:
        results = search_sessions(
            args.query,
            sessions,
            aggregation_root=_aggregation_root(args),
            cwd_lookup=cwd_lookup or None,
            titles_only=getattr(args, "titles_only", False),
        )
    except SearchError as exc:
        print(
            f"search: {exc}\nTranscripts were not searched. "
            "--titles-only searches titles without ripgrep.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    provider_filter = getattr(args, "provider", None)
    project_filter = getattr(args, "project", None)
    since = getattr(args, "since", None)
    since_dt = _parse_cli_timestamp(since, "--since") if since else None
    until = getattr(args, "until", None)
    until_dt = _parse_cli_timestamp(until, "--until") if until else None

    out = []
    for r in results:
        if provider_filter and r.provider.value != provider_filter:
            continue
        if project_filter and r.project_path != project_filter:
            continue
        # A date bound cannot be judged for a result with no timestamp.
        if since_dt and (r.timestamp is None or r.timestamp < since_dt):
            continue
        if until_dt and (r.timestamp is None or r.timestamp > until_dt):
            continue
        out.append({
            # ``id`` matches the field name ``sesh sessions`` uses;
            # ``session_id`` is kept for existing consumers.
            "id": r.session_id,
            "session_id": r.session_id,
            "provider": r.provider.value,
            "project_path": r.project_path,
            "title": r.title,
            "timestamp": r.timestamp.isoformat() if r.timestamp else None,
            "matched_in": list(r.matched_in),
            "matched_line": r.matched_line,
            "file_path": r.file_path,
            "host": r.host,
            "agent_id": r.agent_id,
        })

    if not getattr(args, "ungrouped", False):
        from sesh.panels import collapse, memberships
        out = collapse(out, memberships(_aggregation_root(args)), ranked=True)

    limit = getattr(args, "limit", None)
    if limit is not None:
        out = out[: max(limit, 0)]

    _json_out(out)


def cmd_bookmarks(args: argparse.Namespace) -> None:
    """List bookmarked sessions as JSON, joined against the index."""
    _refuse_bookmarks_in_aggregation(args)

    from sesh.bookmarks import load_bookmarks
    from sesh.cache import load_index

    marked = load_bookmarks()

    # Join against the index when one exists; bookmarks are still listed
    # (flagged in_index=false) when the index is missing or stale.
    by_key: dict[tuple[str, str], dict] = {}
    index = load_index()
    if index:
        for s in index.get("sessions", []):
            by_key[(s["provider"], s["id"])] = s

    out = []
    for provider, session_id in sorted(marked):
        s = by_key.get((provider, session_id))
        if s is None:
            out.append({
                "session_id": session_id,
                "provider": provider,
                "in_index": False,
            })
        else:
            out.append({
                "session_id": session_id,
                "provider": provider,
                "in_index": True,
                "project_path": s["project_path"],
                "summary": s["summary"],
                "timestamp": s["timestamp"],
                "message_count": s["message_count"],
                "model": s["model"],
                "input_tokens": s.get("input_tokens"),
                "output_tokens": s.get("output_tokens"),
                "cumulative_input_tokens": s.get("cumulative_input_tokens"),
                "host": s.get("host"),
            })

    _json_out(out)


def _delete_history(provider, session, dry_run: bool) -> dict:
    """Run ``provider.delete_history`` and return its JSON fields for one session."""
    try:
        report = provider.delete_history(session, dry_run=dry_run)
    except Exception as exc:
        return {"history_error": str(exc)}
    return {"history": report.to_dict()}


def _prompt_for_history(pairs, *, force: bool) -> bool:
    """Ask whether to also remove prompt history for ``(provider, session)`` pairs.

    Asked after the delete confirmation and before anything is deleted, and
    only in interactive runs without ``--force`` that have something to
    remove. The answer defaults to no; Ctrl-C aborts the whole command.
    """
    if force or not sys.stdin.isatty():
        return False
    entries = 0
    paste_files = 0
    paths: set[str] = set()
    for provider, session in pairs:
        try:
            report = provider.delete_history(session, dry_run=True)
        except Exception:
            continue
        entries += sum(report.removed.values())
        paste_files += len(report.files_removed)
        paths.update(report.removed)
    if not entries:
        return False

    home = str(Path.home())
    where = ", ".join(
        sorted("~" + p[len(home):] if p.startswith(home + os.sep) else p for p in paths)
    )
    noun = "entry" if entries == 1 else "entries"
    extra = ""
    if paste_files:
        extra = f" and {paste_files} paste-cache file{'' if paste_files == 1 else 's'}"
    try:
        answer = input(
            f"Also delete {entries} prompt-history {noun}{extra} from {where}? [y/N] "
        )
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.", file=sys.stderr)
        raise SystemExit(1)
    return answer.strip().lower() in ("y", "yes")


def _clean_empty(args: argparse.Namespace) -> None:
    """Delete sessions with no conversation (e.g. only ``/model`` was run)."""
    from sesh.cache import _dict_to_session
    from sesh.viewcache import remove_view

    index = _refresh_index(args)
    targets = [s for s in index["sessions"] if s.get("is_empty")]
    with_history = getattr(args, "history", False)

    work = []
    for data in targets:
        session = _dict_to_session(data)
        work.append((data, session, _provider_for_session(session, None)))

    if targets and not args.dry_run:
        _confirm_destructive(
            f"Delete {len(targets)} empty session(s)?",
            force=args.force,
        )
        if not with_history:
            with_history = _prompt_for_history(
                [(p, s) for _, s, p in work if p is not None], force=args.force
            )

    deleted = []
    errors = []
    for data, session, provider in work:
        out_entry = {
            "session_id": data["id"],
            "provider": data["provider"],
            "project_path": data["project_path"],
            "summary": data["summary"],
        }
        if args.dry_run:
            if with_history and provider is not None:
                out_entry.update(_delete_history(provider, session, dry_run=True))
            deleted.append(out_entry)
            continue
        if provider is None:
            continue
        try:
            provider.delete_session(session)
            remove_view(session.id)
        except Exception as exc:
            out_entry["error"] = str(exc)
            errors.append(out_entry)
            continue
        if with_history:
            out_entry.update(_delete_history(provider, session, dry_run=False))
        deleted.append(out_entry)

    out: dict = {"deleted": deleted, "total": len(deleted), "dry_run": args.dry_run}
    if errors:
        out["errors"] = errors
    _json_out(out)
    if any("history_error" in d for d in deleted):
        raise SystemExit(1)


def cmd_clean(args: argparse.Namespace) -> None:
    """Delete sessions matching a search query, or with ``--empty`` all empty ones."""
    _refuse_in_aggregation(args, "clean")

    if getattr(args, "empty", False):
        if args.query:
            print("clean: pass either a query or --empty, not both", file=sys.stderr)
            raise SystemExit(2)
        _clean_empty(args)
        return
    if not args.query:
        print("clean: a query (or --empty) is required", file=sys.stderr)
        raise SystemExit(2)

    from sesh.models import Provider, SessionMeta
    from sesh.search import SearchError, ripgrep_search

    with_history = getattr(args, "history", False)

    try:
        results = ripgrep_search(args.query, cwd_lookup=_build_cwd_lookup())
    except SearchError as exc:
        print(f"clean: {exc}\nNothing was deleted.", file=sys.stderr)
        raise SystemExit(1) from None

    if not results:
        _json_out({"deleted": [], "total": 0, "dry_run": args.dry_run})
        return

    # Deduplicate targets before confirmation so the count is accurate.
    targets: list[tuple[dict, str]] = []
    seen_targets: set[tuple[str, str, str]] = set()

    for r in results:
        # Search provenance points to the file containing the match.  A native
        # child hit may separately identify the root transcript that owns the
        # session and must be passed to the provider for deletion.
        root_or_matched_path = r.root_file_path or r.file_path
        if r.provider == Provider.CLAUDE:
            source_path = str(Path(r.file_path).parent)
        elif r.provider == Provider.CODEX:
            source_path = root_or_matched_path
        elif r.provider == Provider.CURSOR:
            source_path = r.file_path
        elif r.provider == Provider.COPILOT:
            source_path = str(Path(r.file_path).parent)
        elif r.provider == Provider.PI:
            source_path = r.file_path
        elif r.provider == Provider.GEMINI:
            source_path = r.file_path
        elif r.provider == Provider.OPENCODE:
            source_path = r.file_path
        elif r.provider == Provider.CLINE:
            source_path = r.file_path
        elif r.provider == Provider.AGY:
            source_path = root_or_matched_path
        else:
            continue

        dedup_key = (r.provider.value, r.session_id, source_path)
        if dedup_key in seen_targets:
            continue
        seen_targets.add(dedup_key)

        entry = {
            "session_id": r.session_id,
            "provider": r.provider.value,
            "file_path": r.file_path,
            "matched_line": r.matched_line,
            "project_path": r.project_path,
            "source_path": source_path,
        }
        targets.append((entry, source_path))

    if not args.dry_run:
        n = len(targets)
        _confirm_destructive(
            f"Delete {n} session(s) matching '{args.query}'?",
            force=args.force,
        )

    from sesh.providers.agy import AgyProvider
    from sesh.providers.claude import ClaudeProvider
    from sesh.providers.cline import ClineProvider
    from sesh.providers.codex import CodexProvider
    from sesh.providers.copilot import CopilotProvider
    from sesh.providers.cursor import CursorProvider
    from sesh.providers.gemini import GeminiProvider
    from sesh.providers.opencode import OpencodeProvider
    from sesh.providers.pi import PiProvider
    from sesh.viewcache import remove_view

    providers_map = {
        Provider.CLAUDE: ClaudeProvider(),
        Provider.CODEX: CodexProvider(),
        Provider.CURSOR: CursorProvider(),
        Provider.COPILOT: CopilotProvider(),
        Provider.PI: PiProvider(),
        Provider.GEMINI: GeminiProvider(),
        Provider.OPENCODE: OpencodeProvider(),
        Provider.CLINE: ClineProvider(),
        Provider.AGY: AgyProvider(),
    }

    work = []
    for entry, source_path in targets:
        provider_enum = Provider(entry["provider"])
        session = SessionMeta(
            id=entry["session_id"],
            project_path=entry["project_path"],
            provider=provider_enum,
            summary="",
            timestamp=datetime.now(tz=timezone.utc),
            source_path=source_path,
        )
        work.append((entry, session, providers_map.get(provider_enum)))

    if not args.dry_run and not with_history:
        with_history = _prompt_for_history(
            [(p, s) for _, s, p in work if p is not None], force=args.force
        )

    deleted = []
    errors = []
    cancelled = False
    delete = _patient_delete()

    for entry, session, provider in work:
        out_entry = {
            "session_id": entry["session_id"],
            "provider": entry["provider"],
            "file_path": entry["file_path"],
            "matched_line": entry["matched_line"],
        }

        if args.dry_run:
            if with_history and provider is not None:
                out_entry.update(_delete_history(provider, session, dry_run=True))
            deleted.append(out_entry)
            continue

        if provider is None:
            continue

        try:
            delete(provider, session)
            remove_view(session.id)
        except _WaitCancelled:
            print("Cancelled. The remaining sessions were kept.", file=sys.stderr)
            cancelled = True
            break
        except Exception as exc:
            out_entry["error"] = str(exc)
            errors.append(out_entry)
            continue
        if with_history:
            out_entry.update(_delete_history(provider, session, dry_run=False))
        deleted.append(out_entry)

    out: dict = {
        "deleted": deleted,
        "total": len(deleted),
        "dry_run": args.dry_run,
    }
    if errors:
        out["errors"] = errors
    if cancelled:
        out["cancelled"] = True

    _json_out(out)
    if cancelled or any("history_error" in d for d in deleted):
        raise SystemExit(1)


def _timestamp_sort_key(session: dict) -> datetime:
    """Parse a session's index timestamp into a comparable, tz-aware datetime.

    Naive timestamps are treated as UTC and unparseable ones sort oldest, so
    the key is always orderable across sessions from different providers/hosts.
    """
    raw = session.get("timestamp")
    parsed: datetime | None = None
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
    if parsed is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_cli_timestamp(value: str, flag: str) -> datetime:
    """Parse an ISO date/datetime CLI argument into a tz-aware datetime.

    Naive values are treated as UTC so they compare cleanly against
    `_timestamp_sort_key` results. Exits with an error on bad input.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        print(
            f"Invalid {flag} value '{value}': expected an ISO date like "
            "2026-06-01 or 2026-06-01T12:00:00.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _resolve_session_matches(
    index: dict, session_id: str, provider: str | None
) -> list[dict]:
    """Resolve a session ID (or the literal ``last``) to index entries.

    For ``last``, returns a single-element list containing the most
    recently active session (the newest ``timestamp`` in the index),
    optionally scoped to one provider. For a regular ID, returns every
    matching entry so callers can apply their own ambiguity policy.
    Exits with an error when nothing matches.
    """
    sessions = index["sessions"]

    if session_id == "last":
        candidates = sessions
        if provider:
            candidates = [s for s in candidates if s["provider"] == provider]
        if not candidates:
            scope = f" for provider '{provider}'" if provider else ""
            print(
                f"No sessions found{scope}. "
                "Run 'sesh refresh' to update the index.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        return [max(candidates, key=_timestamp_sort_key)]

    matches = [s for s in sessions if s["id"] == session_id]
    if provider:
        matches = [s for s in matches if s["provider"] == provider]
    if not matches:
        print(
            f"Session '{session_id}' not found. "
            "Run 'sesh refresh' to update the index.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return matches


def _delete_panel(args, session, index: dict, providers_map: dict) -> None:
    """Delete every session of the panel ``session`` belongs to, and the panel."""
    from sesh.cache import _dict_to_session
    from sesh.panels import delete_panel, deletion_plan
    from sesh.viewcache import remove_view

    def plan(current: dict):
        return deletion_plan(
            session, {"": [_dict_to_session(s) for s in current["sessions"]]}
        )

    with_history = getattr(args, "history", False)
    try:
        group, found = plan(index)
    except ValueError as exc:
        print(f"Panel not deleted: {exc}", file=sys.stderr)
        raise SystemExit(1)
    missing = sorted(set(group["members"]) - found.keys())
    info = {
        "panel_id": group["id"],
        "sessions": [
            {
                "session_id": item.id,
                "provider": name,
                "project_path": item.project_path,
                "summary": item.summary,
            }
            for name, item in found.items()
        ],
        "skipped": missing,
    }
    pairs = [(providers_map[item.provider], item) for item in found.values()]

    if args.dry_run:
        out = {"would_delete_panel": info, "dry_run": True}
        if with_history:
            out["history"] = {
                item.provider.value: _delete_history(provider, item, dry_run=True)
                for provider, item in pairs
            }
        _json_out(out)
        return

    listing = "".join(f"  {name + ':':<10} {item.id}\n" for name, item in found.items())
    if missing:
        listing += f"  Not indexed, will be skipped: {', '.join(missing)}\n"
    _confirm_destructive(
        f"This session is part of a panel. About to delete the whole panel:\n"
        f"  Summary:   {session.summary}\n"
        + listing
        + "  Also deletes the saved answers and the panel's work folders.\n"
        + ("  Prompt history will also be removed.\n" if with_history else "")
        + "Use --session-only to delete just the one session.\n"
        "Delete the panel and these sessions?",
        force=args.force,
    )
    if args.force:
        print(
            f"Deleting the whole panel {group['id']}: "
            + ", ".join(f"{name} {item.id}" for name, item in found.items()),
            file=sys.stderr,
        )
    if not with_history:
        with_history = _prompt_for_history(pairs, force=args.force)

    removed: list[str] = []
    history: dict = {}
    delete = _patient_delete()

    def remove(item) -> None:
        provider = providers_map[item.provider]
        delete(provider, item)
        removed.append(item.provider.value)
        remove_view(item.id)
        if with_history:
            history[item.provider.value] = _delete_history(
                provider, item, dry_run=False
            )

    try:
        # The panel may have gained a member while the prompt was open.
        if plan(index) != (group, found):
            raise ValueError("Panel changed. Run the command again")
        delete_panel(group, found, remove)
    except _WaitCancelled:
        # Codex goes first, so nothing else was deleted before the wait.
        print("Cancelled. Nothing was deleted.", file=sys.stderr)
        raise SystemExit(1) from None
    except (Exception, KeyboardInterrupt) as exc:
        done = ", ".join(removed) or "none"
        reason = "interrupted" if isinstance(exc, KeyboardInterrupt) else exc
        print(f"Delete stopped: {reason}. Sessions deleted: {done}", file=sys.stderr)
        raise SystemExit(1)

    out = {"deleted_panel": info}
    if with_history:
        out["history"] = history
    _json_out(out)
    if any("history_error" in report for report in history.values()):
        raise SystemExit(1)


def cmd_delete(args: argparse.Namespace) -> None:
    """Delete a session (or its whole panel) by ID, or the latest with ``last``."""
    _refuse_in_aggregation(args, "delete")
    index = _refresh_index(args)

    matches = _resolve_session_matches(index, args.session_id, args.provider)

    # Codex can split one session over several files, each with an index entry.
    providers = ", ".join(sorted(set(m["provider"] for m in matches)))
    if "," in providers:
        print(
            f"Session '{args.session_id}' exists in multiple providers: {providers}. "
            "Use --provider to disambiguate.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    session_data = matches[0]
    with_history = getattr(args, "history", False)

    info = {
        "session_id": session_data["id"],
        "provider": session_data["provider"],
        "project_path": session_data["project_path"],
        "summary": session_data["summary"],
        "timestamp": session_data["timestamp"],
    }

    from sesh.cache import _dict_to_session
    from sesh.models import Provider
    from sesh.providers.agy import AgyProvider
    from sesh.providers.claude import ClaudeProvider
    from sesh.providers.cline import ClineProvider
    from sesh.providers.codex import CodexProvider
    from sesh.providers.copilot import CopilotProvider
    from sesh.providers.cursor import CursorProvider
    from sesh.providers.gemini import GeminiProvider
    from sesh.providers.opencode import OpencodeProvider
    from sesh.providers.pi import PiProvider

    providers_map = {
        Provider.CLAUDE: ClaudeProvider(),
        Provider.CODEX: CodexProvider(),
        Provider.CURSOR: CursorProvider(),
        Provider.COPILOT: CopilotProvider(),
        Provider.PI: PiProvider(),
        Provider.GEMINI: GeminiProvider(),
        Provider.OPENCODE: OpencodeProvider(),
        Provider.CLINE: ClineProvider(),
        Provider.AGY: AgyProvider(),
    }

    session = _dict_to_session(session_data)
    provider = providers_map.get(session.provider)

    if provider is None:
        print(
            f"Unknown provider '{session.provider.value}'.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    panel_note = ""
    if not getattr(args, "session_only", False):
        from sesh.panels import memberships

        if (session.host, session.provider.value, session.id) in memberships():
            if not args.provider:
                _delete_panel(args, session, index, providers_map)
                return
            # A provider filter must never widen the delete to other providers.
            # Name the ID: without --provider, 'last' can be another session.
            panel_note = (
                "This session is part of a panel. --provider deletes only this "
                "session and keeps the rest of the panel.\n"
                f"To delete the whole panel instead: sesh delete {session.id}\n"
            )
    if panel_note and (args.force or args.dry_run):
        print(panel_note, end="", file=sys.stderr)

    if not args.dry_run:
        _confirm_destructive(
            f"About to delete session:\n"
            f"  Provider:  {session_data['provider']}\n"
            f"  Project:   {session_data['project_path']}\n"
            f"  Summary:   {session_data['summary']}\n"
            f"  Timestamp: {session_data['timestamp']}\n"
            + ("  History:   prompt history will also be removed\n" if with_history else "")
            + panel_note
            + "Delete this session?",
            force=args.force,
        )
        if not with_history:
            with_history = _prompt_for_history([(provider, session)], force=args.force)

    if args.dry_run:
        out = {"would_delete": info, "dry_run": True}
        if with_history:
            out.update(_delete_history(provider, session, dry_run=True))
        _json_out(out)
        return

    try:
        _patient_delete()(provider, session)
    except _WaitCancelled:
        print("Cancelled. Nothing was deleted.", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as exc:
        print(f"Delete failed: {exc}", file=sys.stderr)
        raise SystemExit(1)

    from sesh.viewcache import remove_view

    remove_view(session.id)

    out = {"deleted": info}
    if with_history:
        out.update(_delete_history(provider, session, dry_run=False))
    _json_out(out)
    if "history_error" in out:
        raise SystemExit(1)


def cmd_resume(args: argparse.Namespace) -> None:
    """Resume a session in its provider's CLI."""
    index = _require_index(args)

    matches = _resolve_session_matches(index, args.session_id, args.provider)
    session_data = matches[0]

    from sesh.cache import _dict_to_session
    from sesh.models import Provider
    from sesh.resume import RESUME_COMMANDS, is_resumable, resume_argv, resume_binary_name
    session = _dict_to_session(session_data)

    if not is_resumable(session):
        if session.host is not None:
            print(
                f"Session from host '{session.host}' is not resumable locally "
                "(run on the source host instead).",
                file=sys.stderr,
            )
        elif session.provider not in RESUME_COMMANDS:
            print(
                f"{session.provider.value} sessions cannot be resumed by "
                "session ID from the CLI.",
                file=sys.stderr,
            )
        elif session.provider is Provider.GEMINI:
            print(
                "This Gemini session's project directory could not be "
                "resolved (unregistered hash dir); resume must run in the "
                "original project directory.",
                file=sys.stderr,
            )
        else:
            print(
                "Cursor IDE sessions cannot be resumed from the CLI.",
                file=sys.stderr,
            )
        raise SystemExit(1)

    cmd_args = resume_argv(session.provider, session.id)
    binary = resume_binary_name(session.provider)
    binary_path = shutil.which(binary)
    if binary_path is None:
        print(
            f"'{binary}' not found on PATH. "
            f"Install it to resume {session.provider.value} sessions.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    os.chdir(session.project_path)
    os.execvp(binary_path, cmd_args)


# Meaning of one ``export --batch`` output line. Programs check this number, so
# raise it when a field changes meaning or goes away, not when one is added.
BATCH_FORMAT = 1


def _message_dict(m) -> dict:
    # Also part of the --batch line format: see BATCH_FORMAT before changing it.
    entry = {
        "role": m.role,
        "content": m.content,
        "content_type": m.content_type,
        "timestamp": m.timestamp.isoformat() if m.timestamp else None,
        "tool_name": m.tool_name,
    }
    if m.tool_input:
        entry["tool_input"] = m.tool_input
    if m.tool_output:
        entry["tool_output"] = m.tool_output
    if m.thinking:
        entry["thinking"] = m.thinking
    if m.is_system:
        entry["hidden"] = True
    if m.label:
        entry["label"] = m.label
    return entry


def _subagent_dict(meta, interior) -> dict:
    return {
        "agent_id": meta.agent_id,
        "description": meta.description,
        "agent_type": meta.agent_type,
        "workflow_id": meta.workflow_id,
        "is_fork": meta.is_fork,
        "tool_use_id": meta.tool_use_id,
        "message_count": meta.message_count,
        "output_tokens": meta.output_tokens,
        "messages": [_message_dict(m) for m in interior],
    }


def _export_flags(args: argparse.Namespace) -> dict[str, bool]:
    """Which content the export flags ask for, beyond ordinary messages."""
    full = getattr(args, "full", False)
    flags = {
        "include_tools": getattr(args, "include_tools", False) or full,
        "include_tool_calls": getattr(args, "include_tool_calls", False),
        "include_thinking": getattr(args, "include_thinking", False) or full,
        "include_hidden": getattr(args, "include_hidden", False),
    }
    if getattr(args, "summary", False) and any(flags.values()):
        print("--summary cannot be combined with --full or --include-*.", file=sys.stderr)
        raise SystemExit(1)
    return flags


def _export_filter(args: argparse.Namespace):
    """The message filter that the export flags ask for."""
    from sesh.models import filter_messages

    flags = _export_flags(args)
    flags["include_system"] = flags.pop("include_hidden")
    if getattr(args, "summary", False):
        return lambda messages: [m for m in filter_messages(messages) if m.role == "user"]
    return lambda messages: filter_messages(messages, **flags)


def _read_batch_requests(stream) -> list[tuple[str, str, str | None]]:
    """Read ``{"provider", "id", "host"}`` lines; repeats are answered once.

    Other fields are ignored, so rows of ``sesh sessions`` can be passed as
    they are. A malformed line fails the whole batch before any output: the
    caller has a bug, unlike a session that has gone since it was listed.
    """
    requests: dict[tuple[str, str, str | None], None] = {}
    try:
        lines = stream.readlines()
    except UnicodeDecodeError as exc:
        print(f"--batch: standard input is not valid text ({exc}).", file=sys.stderr)
        raise SystemExit(1)
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            key = (row["provider"], row["id"], row.get("host"))
            if not (isinstance(key[0], str) and isinstance(key[1], str)
                    and (key[2] is None or isinstance(key[2], str))):
                raise TypeError
        except (ValueError, TypeError, KeyError, AttributeError):
            print(
                f"--batch: line {number} of standard input is not a JSON object "
                'with "provider" and "id" (and optionally "host").',
                file=sys.stderr,
            )
            raise SystemExit(1)
        requests[key] = None
    return list(requests)


def _cmd_export_batch(args: argparse.Namespace) -> None:
    """Export the sessions listed on stdin, one JSON line per stored copy."""
    for given, name in (
        (args.session_id is not None, "a session ID"),
        (getattr(args, "file", None), "--file"),
        (getattr(args, "provider", None), "--provider"),
        (getattr(args, "output", None), "--output (redirect stdout instead)"),
        (args.output_format not in (None, "json"), f"--format {args.output_format}"),
    ):
        if given:
            print(f"--batch cannot be combined with {name}.", file=sys.stderr)
            raise SystemExit(1)
    keep = _export_filter(args)
    if sys.stdin.isatty():
        print("--batch reads the sessions to export from standard input, "
              "one JSON object per line.", file=sys.stderr)
        raise SystemExit(1)
    requests = _read_batch_requests(sys.stdin)
    if not requests:
        return

    from sesh.cache import _dict_to_session
    from sesh.read_errors import collect, describe

    rows: dict[tuple[str, str], list[dict]] = {}
    for row in _refresh_index(args)["sessions"]:
        rows.setdefault((row["provider"], row["id"]), []).append(row)

    # One provider object per host for the whole run. Some scan every file of
    # the provider before the first load, which must not repeat per session.
    from sesh.providers.codex_store import current_copy

    providers: dict = {}
    agg_root = _aggregation_root(args)
    with_agents = not (getattr(args, "no_agents", False) or getattr(args, "summary", False))

    def write(provider, sid, host, fields) -> None:
        record = {"format": BATCH_FORMAT, "provider": provider, "id": sid, "host": host}
        sys.stdout.write(json.dumps({**record, **fields}) + "\n")

    def load(row) -> dict:
        session = _dict_to_session(row)
        if row.get("source_path") and not current_copy(Path(row["source_path"])).exists():
            raise FileNotFoundError("transcript no longer exists")
        key = (session.host, session.provider)
        if key not in providers:
            providers[key] = _provider_for_session(session, agg_root)
        provider = providers[key]
        with collect() as problems:
            messages = provider.get_messages(session)
        if problems:  # some or all of the transcript is missing from messages
            return {"error": problems[0]}
        fields = {"messages": [_message_dict(m) for m in keep(messages)]}
        if with_agents and hasattr(provider, "load_subagents"):
            # A broken sub-agent file must not cost the session itself.
            try:
                with collect() as problems:
                    loaded = provider.load_subagents(session)
                agents = [_subagent_dict(meta, keep(interior)) for meta, interior in loaded]
                if agents:
                    fields["subagents"] = agents
                if problems:
                    fields["subagents_error"] = problems[0]
            except Exception as exc:
                fields["subagents_error"] = describe(exc)
        return fields

    try:
        for provider, sid, host in requests:
            seen = set()
            for row in rows.get((provider, sid), []):
                if host is not None and row.get("host") != host:
                    continue
                source = row.get("source_path")
                copy = (row.get("host"), os.path.realpath(source) if source else None)
                if source and copy in seen:  # the same file through a symlink
                    continue
                seen.add(copy)
                try:
                    fields = load(row)
                except Exception as exc:
                    fields = {"error": describe(exc)}
                # As `sesh sessions` gives them, and on errors too, so that a
                # caller can tell the copies of a session apart.
                about = {k: row.get(k) for k in ("project_path", "summary", "model", "timestamp")}
                write(provider, sid, row.get("host"), {**about, **fields})
            if not seen:
                write(provider, sid, host, {"error": "session not found"})
        sys.stdout.flush()
    except BrokenPipeError:
        # The reader stopped early. Keep Python's exit from raising it again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(1) from None


def cmd_export(args: argparse.Namespace) -> None:
    """Export a session to Markdown or JSON, to stdout or a file."""
    if getattr(args, "batch", False):
        _cmd_export_batch(args)
        return

    keep = _export_filter(args)
    session, messages = _resolve_export_source(args)
    output_format = args.output_format or "md"
    messages = keep(messages)
    subagents = []
    if not getattr(args, "summary", False):
        subagents = _resolve_subagents(session, args, **_export_flags(args))

    if output_format == "json":
        payload = {
            "session_id": session.id,
            "provider": session.provider.value,
            "project_path": session.project_path,
            "model": session.model,
            "timestamp": session.timestamp.isoformat(),
            "messages": [_message_dict(m) for m in messages],
        }
        if subagents:
            payload["subagents"] = [_subagent_dict(meta, interior) for meta, interior in subagents]
        content = json.dumps(payload, indent=2) + "\n"
    elif output_format == "html":
        from sesh.export import format_session_html

        content = format_session_html(session, messages, subagents)
    else:
        from sesh.export import format_session_markdown

        content = format_session_markdown(session, messages, subagents) + "\n"

    output = getattr(args, "output", None)
    if output is None:
        sys.stdout.write(content)
        return

    out_path = Path(os.path.abspath(os.path.expanduser(output)))
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        raise SystemExit(1)

    _json_out({
        "exported": {
            "session_id": session.id,
            "provider": session.provider.value,
            "format": output_format,
            "path": str(out_path),
            "bytes": len(content.encode("utf-8")),
        }
    })


def cmd_view(args: argparse.Namespace) -> None:
    """Render a session to a self-contained HTML file and open it in a browser."""
    import webbrowser

    from sesh.export import format_session_html
    from sesh.models import filter_messages
    from sesh.viewcache import sweep_view_cache, write_view

    session, messages = _resolve_export_source(args)

    include_tools = getattr(args, "include_tools", False) or getattr(args, "full", False)
    include_thinking = getattr(args, "include_thinking", False) or getattr(args, "full", False)
    include_hidden = getattr(args, "include_hidden", False)

    messages = filter_messages(
        messages,
        include_tools=include_tools,
        include_thinking=include_thinking,
        include_system=include_hidden,
    )

    subagents = _resolve_subagents(
        session,
        args,
        include_tools=include_tools,
        include_thinking=include_thinking,
        include_hidden=include_hidden,
    )

    content = format_session_html(session, messages, subagents)

    # Write to a stable per-session path so re-running 'sesh view' reuses the
    # same file:// URL and the browser refreshes the existing tab (with new=0)
    # instead of opening a new one. write_view keeps the original mkstemp
    # security properties (user-private 0700 dir, 0600 file, O_NOFOLLOW).
    try:
        out_path = write_view(session.id, content)
    except OSError as exc:
        print(f"View failed: {exc}", file=sys.stderr)
        raise SystemExit(1)

    # Opportunistically GC stale view files (pure cache, always regenerable).
    sweep_view_cache()

    print(str(out_path))
    if not getattr(args, "no_open", False):
        webbrowser.open(out_path.as_uri(), new=0)


def cmd_follow(args: argparse.Namespace) -> None:
    """Open a live-updating HTML view and serve it until interrupted."""
    import threading
    import webbrowser

    from sesh.liveview import LiveViewError, LiveViewServer
    from sesh.models import filter_messages

    session, _messages = _resolve_export_source(args)
    provider = _provider_for_session(session, _aggregation_root(args))
    if provider is None:
        print(f"Follow failed: no provider for {session.provider.value}", file=sys.stderr)
        raise SystemExit(1)

    include_tools = getattr(args, "include_tools", False) or getattr(args, "full", False)
    include_thinking = getattr(args, "include_thinking", False) or getattr(args, "full", False)
    include_hidden = getattr(args, "include_hidden", False)

    def load_snapshot():
        messages = filter_messages(
            provider.get_messages(session),
            include_tools=include_tools,
            include_thinking=include_thinking,
            include_system=include_hidden,
        )
        subagents = _resolve_subagents(
            session,
            args,
            include_tools=include_tools,
            include_thinking=include_thinking,
            include_hidden=include_hidden,
        )
        return session, messages, subagents

    server = LiveViewServer(load_snapshot)
    try:
        url = server.start()
    except LiveViewError as exc:
        print(f"Follow failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(url, flush=True)
    if not getattr(args, "no_open", False):
        webbrowser.open(url, new=0)

    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


def cmd_snapshot_save(args: argparse.Namespace) -> None:
    """Capture the current Terminal state and save it to disk."""
    from sesh import snapshots

    try:
        snap = snapshots.capture()
    except (snapshots.SnapshotsUnsupportedError, snapshots.SnapshotsBackendError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

    path = snapshots.save(snap)
    resumable = sum(1 for t in snap.tabs if t.resume is not None)
    guessed = sum(1 for t in snap.tabs if t.resume is not None and t.resume.is_guess)
    _json_out({
        "id": snap.id,
        "path": str(path),
        "tab_count": len(snap.tabs),
        "resumable": resumable,
        "guessed": guessed,
    })


def cmd_snapshot_list(args: argparse.Namespace) -> None:
    """Print all stored snapshots as JSON, newest first."""
    from sesh import snapshots

    summaries = snapshots.list_snapshots()
    _json_out([s.to_dict() for s in summaries])


def cmd_snapshot_show(args: argparse.Namespace) -> None:
    """Print the full JSON for one snapshot."""
    from sesh import snapshots

    try:
        snap = snapshots.load(args.snapshot_id)
    except snapshots.SnapshotsNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
    except snapshots.SnapshotsSchemaError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

    _json_out(snap.to_dict())


def cmd_snapshot_reopen(args: argparse.Namespace) -> None:
    """Reopen tabs from a stored snapshot."""
    from sesh import snapshots

    try:
        snap = snapshots.load(args.snapshot_id)
    except snapshots.SnapshotsNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

    try:
        report = snapshots.restore(
            snap,
            include_shells=args.all,
            dry_run=args.dry_run,
        )
    except (snapshots.SnapshotsUnsupportedError, snapshots.SnapshotsBackendError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

    _json_out(report.to_dict())


def cmd_snapshot_delete(args: argparse.Namespace) -> None:
    """Remove a stored snapshot."""
    from sesh import snapshots

    try:
        snap = snapshots.load(args.snapshot_id)
    except snapshots.SnapshotsNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

    info = {
        "id": snap.id,
        "created_at": snap.created_at,
        "host": snap.host,
        "tab_count": len(snap.tabs),
    }

    if args.dry_run:
        _json_out({"would_delete": info, "dry_run": True})
        return

    _confirm_destructive(
        f"Delete snapshot '{snap.id}' ({len(snap.tabs)} tabs)?",
        force=args.force,
    )

    snapshots.delete(args.snapshot_id)
    _json_out({"deleted": info})


def cmd_move(args: argparse.Namespace) -> None:
    """Move a project and rewrite provider metadata."""
    _refuse_in_aggregation(args, "move")
    from sesh.move import move_project

    old_path = os.path.abspath(os.path.expanduser(args.old_path))
    new_path = os.path.abspath(os.path.expanduser(args.new_path))

    try:
        reports = move_project(
            old_path=old_path,
            new_path=new_path,
            full_move=not args.metadata_only,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

    out_reports = []
    had_errors = False
    for report in reports:
        if not report.success:
            had_errors = True
        out_reports.append({
            "provider": report.provider.value,
            "success": report.success,
            "files_modified": report.files_modified,
            "dirs_renamed": report.dirs_renamed,
            "error": report.error,
        })

    _json_out({
        "old_path": old_path,
        "new_path": new_path,
        "full_move": not args.metadata_only,
        "dry_run": args.dry_run,
        "reports": out_reports,
    })

    if had_errors:
        print("One or more providers reported move errors.", file=sys.stderr)
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="sesh",
        description=(
            "Browse and search LLM coding sessions (Claude Code, Codex, Cursor, "
            "Copilot, pi, Gemini, opencode, Cline, Antigravity).\n\n"
            "With no subcommand, launches the interactive TUI.\n"
            "Use subcommands for JSON output suitable for scripts and LLM agents.\n\n"
            "Typical workflow:\n"
            "  sesh refresh            # discover sessions and build the index\n"
            "  sesh projects           # list all projects\n"
            "  sesh sessions           # list all sessions\n"
            "  sesh stats              # aggregate session statistics\n"
            "  sesh messages <id>      # read a session's messages\n"
            "  sesh search <query>     # full-text search across sessions\n"
            "  sesh bookmarks          # list bookmarked sessions\n"
            "  sesh delete <id>        # delete a single session by ID\n"
            "  sesh clean <query>      # delete sessions matching a query\n"
            "  sesh resume <id>        # resume a session in its provider's CLI\n"
            "  sesh export <id>        # export a session to Markdown or JSON\n"
            "  sesh view <id>          # render a session as HTML in the browser\n"
            "  sesh follow <id>        # follow a session live in the browser\n"
            "  sesh move <old> <new>   # move project path + update metadata\n"
            "  sesh snapshot save      # capture Terminal.app tabs (macOS only)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "--aggregation-root",
        metavar="PATH",
        default=None,
        help=(
            "Browse sessions from a multi-host aggregation root instead of $HOME. "
            "Each immediate subdirectory is treated as one host's mirrored "
            "$HOME (.claude/, .codex/, .pi/, ...). Read-only: resume, delete, "
            "clean, and move are disabled. Defaults to $SESH_AGGREGATION_ROOT."
        ),
    )

    sub = parser.add_subparsers(dest="command")

    # refresh
    sub.add_parser(
        "refresh",
        help="Run full discovery across all providers and rebuild the index",
        description=(
            "Scan Claude Code, Codex, Cursor, Copilot, pi, Gemini, opencode, Cline, and Antigravity "
            "session directories, "
            "then write the index (default: ~/.cache/sesh/index.json, "
            "or $XDG_CACHE_HOME/sesh/index.json) for fast querying. "
            "Run this before other commands, or to pick up new sessions."
        ),
    )

    # doctor
    p_doctor = sub.add_parser(
        "doctor",
        help="Diagnose provider roots, discovery, dependencies, and app paths",
        description="Run fresh read-only provider diagnostics and print JSON.",
    )
    p_doctor.add_argument(
        "--provider", choices=PROVIDER_CHOICES, metavar="NAME",
        help="Diagnose only one provider",
    )
    p_doctor.add_argument(
        "--strict", action="store_true",
        help="Exit 1 when the report contains warnings or errors",
    )
    p_doctor.add_argument(
        "--human", action="store_true",
        help="Print a concise human-friendly report instead of JSON",
    )

    # projects
    sub.add_parser(
        "projects",
        help="List discovered projects as JSON",
        description="Print all projects from the index as a JSON array.",
    )

    # sessions
    p_sessions = sub.add_parser(
        "sessions",
        help="List sessions as JSON, with optional filters",
        description=(
            "Print sessions from the index as a JSON array. "
            "Use --project, --provider, --since, --until, --bookmarked, "
            "and --limit to narrow results."
        ),
    )
    p_sessions.add_argument("--ungrouped", action="store_true",
                         help="Show every native panel member separately")
    p_sessions.add_argument(
        "--project",
        metavar="PATH",
        help="Filter to sessions for this project path",
    )
    p_sessions.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help=(
            "Filter to sessions from this provider "
            "(claude, codex, cursor, copilot, pi, gemini, opencode, cline, agy)"
        ),
    )
    p_sessions.add_argument(
        "--since",
        metavar="DATE",
        help=(
            "Only sessions at or after this ISO date/datetime "
            "(e.g. 2026-06-01; naive values are treated as UTC)"
        ),
    )
    p_sessions.add_argument(
        "--until",
        metavar="DATE",
        help=(
            "Only sessions at or before this ISO date/datetime "
            "(e.g. 2026-06-01; naive values are treated as UTC)"
        ),
    )
    p_sessions.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help=(
            "Return at most N sessions, newest first "
            "(sorted by timestamp descending before slicing)"
        ),
    )
    p_sessions.add_argument(
        "--bookmarked",
        action="store_true",
        help="Only bookmarked sessions (disabled in aggregation mode)",
    )

    # stats
    p_stats = sub.add_parser(
        "stats",
        help="Aggregate session statistics as JSON",
        description=(
            "Aggregate session counts, token totals, and activity ranges from "
            "the index: per-provider and per-project rollups plus an overall "
            "totals block. Token sums only cover sessions that report token "
            "data (counted separately as sessions_with_tokens); "
            "cumulative_input_tokens falls back to input_tokens for sessions "
            "without a cumulative figure. Use --project or --provider to "
            "narrow the input set."
        ),
    )
    p_stats.add_argument(
        "--project",
        metavar="PATH",
        help="Only aggregate sessions for this project path",
    )
    p_stats.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help=(
            "Only aggregate sessions from this provider "
            "(claude, codex, cursor, copilot, pi, gemini, opencode, cline, agy)"
        ),
    )

    # messages
    p_messages = sub.add_parser(
        "messages",
        help="Load messages for a session as JSON",
        description=(
            "Load and print messages for a given session ID, or for the most "
            "recently active session with the literal 'last' (with --provider, "
            "'last' is scoped to that provider). "
            "System messages are always excluded. "
            "Use --summary to see only user messages."
        ),
    )
    p_messages.add_argument(
        "session_id",
        help="The session ID to load messages for, or 'last' for the most recent session",
    )
    p_messages.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help="Disambiguate if the same ID exists in multiple providers",
    )
    p_messages.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Max messages to return (default: 50)",
    )
    p_messages.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Skip the first N messages (default: 0)",
    )
    p_messages.add_argument(
        "--summary",
        action="store_true",
        help="Only return user messages (skip assistant and tool messages)",
    )
    p_messages.add_argument(
        "--include-tools",
        action="store_true",
        help="Include tool call and result messages",
    )
    p_messages.add_argument(
        "--include-thinking",
        action="store_true",
        help="Include thinking/reasoning messages",
    )
    p_messages.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden records (provider-injected/system text, local commands)",
    )
    p_messages.add_argument(
        "--full",
        action="store_true",
        help="Include all message types (tools + thinking)",
    )

    # search
    p_search = sub.add_parser(
        "search",
        help="Search session titles and transcript text",
        description=(
            "Search session titles and transcript text (case-insensitive; a "
            "literal string unless the query contains regex metacharacters). "
            "Prints one JSON object per matching session with its id, title, "
            "timestamp, where the query matched (matched_in: title and/or "
            "content), and a snippet (matched_line). Title matches come first, "
            "then the most recently active. Only text the transcript shows is "
            "searched (messages, tool calls and results, thinking), never "
            "encoded payloads or record metadata. Transcript search needs "
            "ripgrep (rg) on PATH; --titles-only does not. Discovers fresh, so "
            "no prior 'sesh refresh' is needed."
        ),
    )
    p_search.add_argument("--ungrouped", action="store_true",
                         help="Show every native panel member separately")
    p_search.add_argument(
        "query",
        help="The search term or regex pattern",
    )
    p_search.add_argument(
        "--titles-only",
        dest="titles_only",
        action="store_true",
        help="Match session titles only; do not search transcript text",
    )
    p_search.add_argument(
        "--since",
        metavar="DATE",
        help=(
            "Only sessions last active at or after this ISO date/datetime "
            "(e.g. 2026-06-01; naive values are treated as UTC)"
        ),
    )
    p_search.add_argument(
        "--until",
        metavar="DATE",
        help=(
            "Only sessions last active at or before this ISO date/datetime "
            "(e.g. 2026-06-01; naive values are treated as UTC)"
        ),
    )
    p_search.add_argument(
        "--limit",
        metavar="N",
        type=int,
        help="Return at most N results, after ranking and filtering",
    )
    p_search.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help="Only return matches from this provider",
    )
    p_search.add_argument(
        "--project",
        metavar="PATH",
        help="Only return matches for this project path",
    )

    # bookmarks
    sub.add_parser(
        "bookmarks",
        help="List bookmarked sessions as JSON",
        description=(
            "Print bookmarked sessions as a JSON array, joined against the "
            "index for metadata. Bookmarks whose sessions are no longer in "
            "the index are still listed, flagged with \"in_index\": false. "
            "Disabled in aggregation mode (bookmarks are local-mode state)."
        ),
    )

    # clean
    p_clean = sub.add_parser(
        "clean",
        help="Delete sessions matching a search query",
        description=(
            "Search for sessions using ripgrep and delete all matches. "
            "Use --dry-run to preview what would be deleted without making changes. "
            "Supports Claude, Codex, Cursor, Copilot, pi, Gemini, opencode, Cline, and Antigravity "
            "sessions. Each match is deleted on its own: a sesh-panel panel's "
            "other sessions and saved answers are kept."
        ),
    )
    p_clean.add_argument(
        "query",
        nargs="?",
        help="The search term or regex pattern to match sessions for deletion",
    )
    p_clean.add_argument(
        "--empty",
        action="store_true",
        help=(
            "Delete sessions with no conversation instead of matching a query "
            "(no prompt you wrote and no real model reply, e.g. only /model)"
        ),
    )
    p_clean.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without actually deleting",
    )
    p_clean.add_argument(
        "--history",
        action="store_true",
        help=(
            "Also remove the session's entries from the provider CLI's prompt "
            "history (Claude, Codex, Gemini; Claude paste-cache files no other "
            "entry references go too). Off by default"
        ),
    )
    p_clean.add_argument(
        "--force",
        action="store_true",
        help="Skip confirmation prompt (required for non-interactive use)",
    )

    # delete
    p_delete = sub.add_parser(
        "delete",
        help="Delete a session, or the panel it belongs to, by ID (or 'last')",
        description=(
            "Delete a session by its ID, or the most recently active session "
            "with the literal 'last'. With --provider, 'last' is scoped to that "
            "provider. Shows a confirmation prompt in interactive terminals. "
            "Non-interactive invocations (piped stdin) are refused unless "
            "--force is passed. Use --dry-run to preview without deleting. "
            "If the session belongs to a sesh-panel panel, the whole panel is "
            "deleted: every member session, the saved answers and the work "
            "folders. With --provider or --session-only, only the one session "
            "is deleted and the rest of the panel stays."
        ),
    )
    p_delete.add_argument(
        "--session-only",
        action="store_true",
        help="Delete just this session even if it belongs to a panel",
    )
    p_delete.add_argument(
        "session_id",
        help="The session ID to delete, or 'last' for the most recent session",
    )
    p_delete.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help=(
            "Match only this provider's sessions, and delete only the one "
            "session even if it belongs to a panel"
        ),
    )
    p_delete.add_argument(
        "--force",
        action="store_true",
        help="Skip confirmation prompt (required for non-interactive use)",
    )
    p_delete.add_argument(
        "--history",
        action="store_true",
        help=(
            "Also remove the session's entries from the provider CLI's prompt "
            "history (Claude, Codex, Gemini; Claude paste-cache files no other "
            "entry references go too). Off by default"
        ),
    )
    p_delete.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without actually deleting",
    )

    # resume
    p_resume = sub.add_parser(
        "resume",
        help="Resume a session in its provider's CLI",
        description=(
            "Look up a session by ID — or the most recently active session "
            "with the literal 'last' (with --provider, 'last' is scoped to "
            "that provider) — and launch the provider's CLI to resume it. "
            "Replaces the sesh process with the provider CLI (claude, codex, agent, or copilot)."
        ),
    )
    p_resume.add_argument(
        "session_id",
        help="The session ID to resume, or 'last' for the most recent session",
    )
    p_resume.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help="Disambiguate if the same ID exists in multiple providers",
    )

    # export
    p_export = sub.add_parser(
        "export",
        help="Export a session, or many with --batch",
        description=(
            "Export all messages from a session to stdout, or to a file with "
            "-o/--output. Accepts a session ID or the literal 'last' for the "
            "most recently active session (with --provider, 'last' is scoped "
            "to that provider), or --file to render a loose Claude transcript "
            ".jsonl by path with no index entry. System messages are excluded. "
            "Default format is Markdown; use --format json for JSON. With "
            "--batch, exports every session listed on standard input in one "
            "run, as one JSON object per line."
        ),
    )
    p_export.add_argument(
        "session_id",
        nargs="?",
        default=None,
        help=(
            "The session ID to export, or 'last' for the most recent session; "
            "omit when using --file or --batch"
        ),
    )
    p_export.add_argument(
        "--file",
        metavar="PATH",
        default=None,
        help=(
            "Render a loose Claude Code transcript .jsonl file directly by "
            "path, bypassing the session index (for archived transcripts)"
        ),
    )
    p_export.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        default=None,
        help=(
            "Write the export to this file (UTF-8) instead of stdout; "
            "prints a small JSON confirmation on success"
        ),
    )
    p_export.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help="Disambiguate if the same ID exists in multiple providers",
    )
    p_export.add_argument(
        "--format",
        dest="output_format",
        choices=["md", "json", "html"],
        default=None,
        help=(
            "Output format: md (Markdown, default), json, or html "
            "(self-contained page with Markdown, code highlighting, and LaTeX)"
        ),
    )
    p_export.add_argument(
        "--include-tools",
        action="store_true",
        help="Include tool call and result messages",
    )
    p_export.add_argument(
        "--include-tool-calls",
        action="store_true",
        help="Include tool calls without their results, which are much larger",
    )
    p_export.add_argument(
        "--summary",
        action="store_true",
        help="Export only user messages, without sub-agents",
    )
    p_export.add_argument(
        "--batch",
        action="store_true",
        help=(
            "Read sessions from standard input, one JSON object per line with "
            "provider, id and optionally host (rows of 'sesh sessions "
            "--ungrouped' work as they are), and print one JSON object per "
            "line. A session that cannot be read gets an error field. One "
            "stored in several files gets a line for each"
        ),
    )
    p_export.add_argument(
        "--include-thinking",
        action="store_true",
        help="Include thinking/reasoning messages",
    )
    p_export.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden records (provider-injected/system text, local commands)",
    )
    p_export.add_argument(
        "--full",
        action="store_true",
        help="Include all message types (tools + thinking)",
    )
    p_export.add_argument(
        "--no-agents",
        dest="no_agents",
        action="store_true",
        help="Exclude provider-native sub-agent transcripts from the export",
    )

    # view
    p_view = sub.add_parser(
        "view",
        help="Render a session as HTML and open it in the browser",
        description=(
            "Render a session as a self-contained HTML page (Markdown, code "
            "highlighting, and LaTeX math), write it to a temp file, and open "
            "it in the default browser. Accepts a session ID or the literal "
            "'last' for the most recently active session (with --provider, "
            "'last' is scoped to that provider), or --file to render a loose "
            "Claude transcript .jsonl by path with no index entry. The file "
            "works offline. Use --no-open to just print the path."
        ),
    )
    p_view.add_argument(
        "session_id",
        nargs="?",
        default=None,
        help=(
            "The session ID to view, or 'last' for the most recent session; "
            "omit when using --file"
        ),
    )
    p_view.add_argument(
        "--file",
        metavar="PATH",
        default=None,
        help=(
            "Render a loose Claude Code transcript .jsonl file directly by "
            "path, bypassing the session index (for archived transcripts)"
        ),
    )
    p_view.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help="Disambiguate if the same ID exists in multiple providers",
    )
    p_view.add_argument(
        "--include-tools",
        action="store_true",
        help="Include tool call and result messages",
    )
    p_view.add_argument(
        "--include-thinking",
        action="store_true",
        help="Include thinking/reasoning messages",
    )
    p_view.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden records (provider-injected/system text, local commands)",
    )
    p_view.add_argument(
        "--full",
        action="store_true",
        help="Include all message types (tools + thinking)",
    )
    p_view.add_argument(
        "--no-agents",
        dest="no_agents",
        action="store_true",
        help="Exclude provider-native sub-agent transcripts from the view",
    )
    p_view.add_argument(
        "--no-open",
        action="store_true",
        help="Write the HTML file and print its path without opening a browser",
    )

    # follow
    p_follow = sub.add_parser(
        "follow",
        help="Open a live-updating session view in the browser",
        description=(
            "Serve a session as a live-updating HTML page and open it in the "
            "default browser. The command remains running until interrupted "
            "with Ctrl-C. This is the command-line equivalent of pressing L "
            "in the TUI."
        ),
    )
    p_follow.add_argument(
        "session_id",
        help="The session ID to follow, or 'last' for the most recent session",
    )
    p_follow.add_argument(
        "--provider",
        metavar="NAME",
        choices=PROVIDER_CHOICES,
        help="Disambiguate if the same ID exists in multiple providers",
    )
    p_follow.add_argument(
        "--include-tools",
        action="store_true",
        help="Include tool call and result messages",
    )
    p_follow.add_argument(
        "--include-thinking",
        action="store_true",
        help="Include thinking/reasoning messages",
    )
    p_follow.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden records (provider-injected/system text, local commands)",
    )
    p_follow.add_argument(
        "--full",
        action="store_true",
        help="Include all message types (tools + thinking)",
    )
    p_follow.add_argument(
        "--no-agents",
        dest="no_agents",
        action="store_true",
        help="Exclude provider-native sub-agent transcripts from the view",
    )
    p_follow.add_argument(
        "--no-open",
        action="store_true",
        help="Print the live URL without opening a browser",
    )

    # move
    p_move = sub.add_parser(
        "move",
        help="Move a project and update provider metadata",
        description=(
            "Move a project directory and update Claude, Codex, and Cursor metadata "
            "to point to the new path. Use --metadata-only if files were moved manually. "
            "Use --dry-run to preview changes without writing anything."
        ),
    )
    p_move.add_argument(
        "old_path",
        help="Project path before the move",
    )
    p_move.add_argument(
        "new_path",
        help="Project path after the move",
    )
    p_move.add_argument(
        "--metadata-only",
        action="store_true",
        help="Only rewrite metadata (do not move files on disk)",
    )
    p_move.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without modifying anything",
    )

    # snapshot
    p_snapshot = sub.add_parser(
        "snapshot",
        help="Manage Terminal.app tab snapshots (macOS only)",
        description=(
            "Capture and reopen Terminal.app tabs running coding-agent sessions. "
            "Resume metadata is resolved at capture time so reopens are deterministic."
        ),
    )
    snap_sub = p_snapshot.add_subparsers(dest="snapshot_action", required=True)

    snap_sub.add_parser(
        "save",
        help="Capture a new snapshot of the current Terminal state",
    )

    snap_sub.add_parser(
        "list",
        help="List stored snapshots as JSON (newest first)",
    )

    p_snap_show = snap_sub.add_parser(
        "show",
        help="Print the full JSON for a snapshot",
    )
    p_snap_show.add_argument("snapshot_id", help="Snapshot ID to show")

    p_snap_reopen = snap_sub.add_parser(
        "reopen",
        help="Reopen Terminal tabs from a snapshot",
    )
    p_snap_reopen.add_argument("snapshot_id", help="Snapshot ID to reopen")
    p_snap_reopen.add_argument(
        "--all",
        action="store_true",
        help="Also reopen plain shell tabs (no resumable session)",
    )
    p_snap_reopen.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the restore plan without spawning any tabs",
    )

    p_snap_delete = snap_sub.add_parser(
        "delete",
        help="Delete a stored snapshot",
    )
    p_snap_delete.add_argument("snapshot_id", help="Snapshot ID to delete")
    p_snap_delete.add_argument(
        "--force",
        action="store_true",
        help="Skip confirmation prompt (required for non-interactive use)",
    )
    p_snap_delete.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without actually deleting",
    )

    args = parser.parse_args()

    if args.command is None:
        # No subcommand — launch the TUI
        from sesh.app import tui_main
        tui_main(aggregation_root=_aggregation_root(args))
    elif args.command == "refresh":
        cmd_refresh(args)
    elif args.command == "doctor":
        cmd_doctor(args)
    elif args.command == "projects":
        cmd_projects(args)
    elif args.command == "sessions":
        cmd_sessions(args)
    elif args.command == "stats":
        cmd_stats(args)
    elif args.command == "messages":
        cmd_messages(args)
    elif args.command == "search":
        cmd_search(args)
    elif args.command == "bookmarks":
        cmd_bookmarks(args)
    elif args.command == "clean":
        cmd_clean(args)
    elif args.command == "delete":
        cmd_delete(args)
    elif args.command == "resume":
        cmd_resume(args)
    elif args.command == "export":
        cmd_export(args)
    elif args.command == "view":
        cmd_view(args)
    elif args.command == "follow":
        cmd_follow(args)
    elif args.command == "move":
        cmd_move(args)
    elif args.command == "snapshot":
        {
            "save": cmd_snapshot_save,
            "list": cmd_snapshot_list,
            "show": cmd_snapshot_show,
            "reopen": cmd_snapshot_reopen,
            "delete": cmd_snapshot_delete,
        }[args.snapshot_action](args)


if __name__ == "__main__":
    main()

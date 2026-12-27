"""Claude Code session provider."""

from __future__ import annotations

import json
import re
import shutil
import sys
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from sesh.cache import _dict_to_session, _session_to_dict
from sesh.models import (
    LiveProcess,
    Message,
    MoveReport,
    Provider,
    SessionMeta,
    SubagentMeta,
    encode_claude_path,
    system_prompt_message,
)
from sesh.prompt_history import HistoryReport, remove_jsonl_entries
from sesh.providers import SessionProvider
from sesh.read_errors import note
from sesh.textio import dump_line, open_exact, open_text, replace_file
from sesh.providers.claude_requests import InjectedMessage, RequestLog
from sesh.providers.history import active_ancestor_ids

CLAUDE_DIR = Path.home() / ".claude"

# How far a ``sessions/{pid}.json`` record's ``startedAt`` may sit from the
# process's own start time and still describe that process (seconds).
_LIVE_RECORD_START_TOLERANCE = 300
PROJECTS_DIR = CLAUDE_DIR / "projects"
HISTORY_FILE = CLAUDE_DIR / "history.jsonl"

# System message prefixes to skip
SYSTEM_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-stdout>",
    "<system-reminder>",
    "Caveat:",
    "This session is being continued from a previous",
    "Invalid API key",
    "Warmup",
    "<task-notification>",
)

#: Claude's marker for an interrupted turn. It stays visible (it explains the
#: next assistant move) but is never used as a session title.
INTERRUPT_PREFIX = "[Request interrupted by user"

#: Model name Claude Code stamps on replies it writes itself (rate-limit
#: notices, "No response requested."); those are not a real model turn.
SYNTHETIC_MODEL = "<synthetic>"

_LOCAL_OUTPUT_PREFIXES = ("<local-command-stdout>", "<local-command-stderr>")
_COMMAND_NAME_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)


def _extract_text(content) -> str:
    """Extract text from string or [{type: 'text', text: '...'}] array format."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
        return "\n".join(parts)
    return ""


def _is_system_message(text: str) -> bool:
    """Check if a user message is actually a system/command message."""
    if not text:
        return True
    return any(text.startswith(p) for p in SYSTEM_PREFIXES)


# Record types whose ``message`` is conversation. Claude Code 2.1.300+ also
# writes ``api-request-blob`` records carrying raw API request messages (no
# uuid/timestamp); those, and any other future type, are not transcript.
_TRANSCRIPT_TYPES = frozenset({"user", "assistant"})


def _transcript_message(entry: dict) -> dict | None:
    """Return a record's ``message`` dict if it is a transcript message.

    Records with no ``type`` are accepted for legacy/minimal transcripts.
    """
    entry_type = entry.get("type")
    if entry_type is not None and entry_type not in _TRANSCRIPT_TYPES:
        return None
    msg = entry.get("message")
    return msg if isinstance(msg, dict) else None


def _shape_system_text(entry: dict) -> str:
    """System prompt text of an ``api-request-shape`` record.

    Claude Code 2.1.301+ logs each distinct request shape once: the ``system``
    text blocks and the tool definitions (which are not rendered).
    """
    shape = entry.get("shape")
    system = shape.get("system") if isinstance(shape, dict) else None
    if isinstance(system, str):
        return system.strip()
    if not isinstance(system, list):
        return ""
    parts = [
        block["text"].strip()
        for block in system
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return "\n\n".join(p for p in parts if p)


def _injected_messages(
    injected: list[InjectedMessage], messages: list[Message]
) -> list[tuple[datetime, int, Message]]:
    """Hidden records for text sent to the model but absent from the transcript.

    Returns ``(timestamp, rank, message)`` sort keys; transcript messages rank
    0. A block that travelled in the same request message as a prompt the
    transcript shows takes that prompt's timestamp and ranks just before or
    after it, as it was sent. Anything else sits at the time of the request
    that first carried it. Text the transcript already renders is skipped
    (compared stripped, and as ``/name args`` for a slash command, because the
    sent copy differs from the record by trailing whitespace).
    """
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    shown: dict[str, list[datetime]] = {}
    for m in messages:
        if m.content_type == "text":
            shown.setdefault(m.content.strip(), []).append(m.timestamp or epoch)

    def rendered_at(text: str) -> list[datetime] | None:
        stripped = text.strip()
        return shown.get(stripped) or shown.get(_command_display(stripped) or "")

    out: list[tuple[datetime, int, Message]] = []
    for item in injected:
        sent = _parse_timestamp(item.timestamp) if item.timestamp else None
        anchor_at: int | None = None
        anchor_ts = sent
        for i, text in enumerate(item.texts):
            earlier = [t for t in rendered_at(text) or () if sent is None or t <= sent]
            if earlier:
                anchor_at, anchor_ts = i, max(earlier)
        for i, text in enumerate(item.texts):
            if rendered_at(text):
                continue
            rank = 0 if anchor_at is None else (-1 if i < anchor_at else 1)
            out.append((anchor_ts or epoch, rank, Message(
                role=item.role,
                content=text,
                timestamp=anchor_ts,
                is_system=True,
                content_type="text",
            )))
    return out


def _command_display(text: str) -> str | None:
    """Return ``/name args`` for a slash-command record's text, else None.

    Claude writes what the user typed as ``<command-name>`` /
    ``<command-message>`` / ``<command-args>`` tags; render it the way it was
    typed rather than hiding the turn behind its raw markup.
    """
    if not text.lstrip().startswith(("<command-name>", "<command-message>")):
        return None
    name_match = _COMMAND_NAME_RE.search(text)
    if not name_match or not name_match.group(1):
        return None
    name = name_match.group(1)
    if not name.startswith("/"):
        name = "/" + name
    args_match = _COMMAND_ARGS_RE.search(text)
    args = args_match.group(1).strip() if args_match else ""
    return f"{name} {args}" if args else name


def _is_meta(entry: dict) -> bool:
    """Whether Claude Code flagged a record ``isMeta`` (hidden in its own UI).

    Claude sets this on text it injects as a user turn: skill bodies, slash
    command expansions, local-command caveats, and image annotations.
    """
    return entry.get("isMeta") is True


def _prompt_text(text: str, is_meta: bool) -> str | None:
    """Return ``text`` when it is a prompt the user wrote (title-eligible)."""
    if (
        not text
        or is_meta
        or _command_display(text) is not None
        or _is_system_message(text)
        or text.startswith(INTERRUPT_PREFIX)
    ):
        return None
    return text


def _record_activity(msg: dict, is_meta: bool) -> tuple[bool, str | None]:
    """Return ``(is_dialogue, command)`` for one transcript message.

    Dialogue is a prompt the user wrote or a real (non-synthetic) model turn;
    a session with neither is empty. ``command`` is the typed slash command,
    used to title an empty session (``/model · no conversation``).
    """
    role = msg.get("role")
    if role == "assistant":
        return msg.get("model") != SYNTHETIC_MODEL, None
    if role != "user":
        return False, None
    text = _extract_text(msg.get("content", ""))
    command = None if is_meta else _command_display(text)
    return _prompt_text(text, is_meta) is not None, command


def _empty_session_summary(commands: list[str]) -> str:
    """Title for a session with no dialogue, from the commands it ran."""
    names = list(dict.fromkeys(commands))
    return f"{' '.join(names)} · no conversation" if names else "No conversation"


def _session_title(
    explicit: str | None,
    last_prompt: str | None,
    commands: list[str],
    has_dialogue: bool,
    fallback: str,
) -> str:
    """Pick a session title: explicit summary, last prompt, or its commands.

    An empty session (no dialogue) is titled by the commands it ran so it reads
    as what it is rather than as injected caveat text.
    """
    if explicit:
        return explicit
    if not has_dialogue:
        return _empty_session_summary(commands)
    if last_prompt:
        return last_prompt[:80] + "..." if len(last_prompt) > 80 else last_prompt
    if commands:
        return commands[-1]
    return fallback


def _update_pending_command(
    pending: Message | None, msg: dict, is_meta: bool, new: list[Message]
) -> Message | None:
    """Hide a slash command answered locally; return the next pending command.

    ``/model`` or ``/config`` is followed by ``<local-command-stdout>`` and never
    reaches the model, so it is hidden like the output. A command that drives a
    turn (a skill, ``/tutor-start``) is followed by an ``isMeta`` expansion
    instead and stays visible as what the user typed. ``new`` holds the
    messages just built from this record (in record order).
    """
    if msg.get("role") != "user":
        return None if new else pending
    text = _extract_text(msg.get("content", ""))
    if text.startswith(_LOCAL_OUTPUT_PREFIXES):
        if pending is not None:
            pending.is_system = True
        return None
    if is_meta:
        return pending
    if new and _command_display(text) is not None:
        return new[0]
    return None if new else pending


def _record_parent(entry: dict) -> str | None:
    """Resolve the logical parent UUID of a record.

    Normally ``parentUuid`` links a record to its predecessor. A compaction
    boundary record, however, sets ``parentUuid: null`` and carries the real
    pre-compaction chain in ``logicalParentUuid`` — following only
    ``parentUuid`` there would sever (and abandon) all pre-compaction history.
    So when ``parentUuid`` is null/absent and ``logicalParentUuid`` is a
    string, we bridge across the boundary via the logical parent.
    """
    parent = entry.get("parentUuid")
    if isinstance(parent, str):
        return parent
    logical = entry.get("logicalParentUuid")
    if parent is None and isinstance(logical, str):
        return logical
    return None


def _content_tool_ids(msg) -> tuple[set[str], set[str]]:
    """Return (tool_use block ids, tool_result answered ids) from a message.

    Claude writes each ``tool_use`` block as its own assistant record; with
    parallel tool calls, each sibling ``tool_result`` attaches (via
    ``parentUuid``) to its own ``tool_use`` record, so only one sits on the
    single leaf-ancestry chain. The others are live conversation, recoverable
    by matching their ``tool_use_id`` against ``tool_use`` ids found on active
    records.
    """
    uses: set[str] = set()
    results: set[str] = set()
    if not isinstance(msg, dict):
        return uses, results
    content = msg.get("content")
    if not isinstance(content, list):
        return uses, results
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "tool_use":
            bid = block.get("id")
            if isinstance(bid, str) and bid:
                uses.add(bid)
        elif btype == "tool_result":
            tid = block.get("tool_use_id")
            if isinstance(tid, str) and tid:
                results.add(tid)
    return uses, results


def _response_id(msg) -> str | None:
    """Return the API response id (``message.id``) of an assistant message.

    Claude writes each content block of one model response as its own record,
    all carrying the same ``message.id``.
    """
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return None
    rid = msg.get("id")
    return rid if isinstance(rid, str) and rid else None


def _resolve_leaf(
    parents: dict[str, str | None],
    explicit_leaf: str | None,
    post_checkpoint_leaf: str | None,
) -> str | None:
    """Pick the active ancestry leaf.

    ``last-prompt`` is a checkpoint, not necessarily the final record: current
    Claude versions can append several completed turns without writing another
    marker. The final main-chain UUID after the latest checkpoint therefore
    takes precedence. Without such a continuation, use the explicit leaf; old
    files without either are projected only when their graph has one leaf.
    """
    if post_checkpoint_leaf is not None:
        return post_checkpoint_leaf
    if explicit_leaf is not None:
        return explicit_leaf
    if not parents:
        return None
    parent_ids = {parent for parent in parents.values() if parent is not None}
    leaves = [entry_id for entry_id in parents if entry_id not in parent_ids]
    return leaves[0] if len(leaves) == 1 else None


def _expand_active_responses(
    active: set[str],
    response_id_by_uuid: dict[str, str],
) -> set[str]:
    """Admit off-chain records belonging to a response that is active.

    Parallel ``tool_use`` blocks are written as a linear run of assistant
    records, but the next turn hangs off whichever ``tool_result`` was written
    last. When results return out of order, the tail of that run is a dead-end
    branch. Such records share ``message.id`` with an active record, so they
    are part of an active response; a rewound response has a new id. Admitted
    records all carry an already-active id, so one pass is complete.
    """
    active_responses = {
        response_id_by_uuid[uid] for uid in active if uid in response_id_by_uuid
    }
    if not active_responses:
        return active
    expanded = set(active)
    for uid, rid in response_id_by_uuid.items():
        if rid in active_responses:
            expanded.add(uid)
    return expanded


def _expand_active_tool_results(
    active: set[str],
    tool_use_by_uuid: dict[str, set[str]],
    tool_result_by_uuid: dict[str, set[str]],
) -> set[str]:
    """Admit off-chain ``tool_result`` records answering active ``tool_use``s.

    A single expansion pass: gather every ``tool_use`` id present on an active
    record, then admit any record whose ``tool_result`` blocks answer one of
    them. tool_result records carry no tool_use blocks, so no cascade is
    possible — one pass is complete.
    """
    active_tool_uses: set[str] = set()
    for uid in active:
        active_tool_uses |= tool_use_by_uuid.get(uid, set())
    if not active_tool_uses:
        return active
    expanded = set(active)
    for uid, answered in tool_result_by_uuid.items():
        if uid not in expanded and answered & active_tool_uses:
            expanded.add(uid)
    return expanded


def _active_ids_from_maps(
    parents: dict[str, str | None],
    explicit_leaf: str | None,
    post_checkpoint_leaf: str | None,
    unlinked_message: bool,
    tool_use_by_uuid: dict[str, set[str]],
    tool_result_by_uuid: dict[str, set[str]],
    response_id_by_uuid: dict[str, str],
) -> set[str] | None:
    """Project the active id set from pre-collected lineage/tool maps (pure).

    Shared by the ``get_messages`` streaming path and ``_parse_sessions``'
    single-scan derivation so both agree on what is active. ``None`` means the
    lineage is unusable and callers keep their legacy linear transcript.
    """
    if unlinked_message:
        return None
    leaf = _resolve_leaf(parents, explicit_leaf, post_checkpoint_leaf)
    active = active_ancestor_ids(parents, leaf)
    if active is None:
        return None
    active = _expand_active_responses(active, response_id_by_uuid)
    return _expand_active_tool_results(active, tool_use_by_uuid, tool_result_by_uuid)


def _collected_active_fields(s: dict) -> dict | None:
    """Derive branch-sensitive discovery fields from a session's collected maps.

    Pure: consumes the lineage/checkpoint maps and ``_records`` gathered during
    :meth:`ClaudeProvider._parse_sessions`' single scan and
    reproduces exactly what a second streaming pass over the active records
    would compute (``message_count``, last user-written ``last_user_message``,
    final ``model``, last-turn context ``input_tokens``, and the
    ``has_dialogue`` / ``commands`` that decide and title an empty session) — with no extra
    file reads. Returns ``None`` when the lineage is unusable so callers keep
    the legacy linear values. "Last" fields resolve by scan order.
    """
    records = s["_records"]
    active = _active_ids_from_maps(
        s["_parents"],
        s["_leaf"],
        s["_post_checkpoint_leaf"],
        s["_unlinked"],
        {uid: rec["uses"] for uid, rec in records.items() if "uses" in rec},
        {uid: rec["results"] for uid, rec in records.items() if "results" in rec},
        {uid: rec["response"] for uid, rec in records.items() if "response" in rec},
    )
    if active is None:
        return None

    message_count = 0
    has_dialogue = False
    commands: list[tuple[int, str]] = []
    last_user: tuple[int, str | None] = (-1, None)
    model: tuple[int, str | None] = (-1, None)
    input_tokens: tuple[int, int | None] = (-1, None)
    for uid in active:
        rec = records.get(uid)
        if rec is None:
            continue
        if rec.get("msg"):
            message_count += 1
        order = rec["order"]
        if rec.get("dialogue"):
            has_dialogue = True
        if "command" in rec:
            commands.append((order, rec["command"]))
        if "user_text" in rec and order > last_user[0]:
            last_user = (order, rec["user_text"])
        if "model" in rec and order > model[0]:
            model = (order, rec["model"])
        if "input" in rec and order > input_tokens[0]:
            input_tokens = (order, rec["input"])
    return {
        "message_count": message_count,
        "last_user_message": last_user[1],
        "model": model[1],
        "input_tokens": input_tokens[1],
        "has_dialogue": has_dialogue,
        "commands": [command for _, command in sorted(commands)],
    }


def _claude_active_ids(files: list[Path], session_id: str) -> set[str] | None:
    """Return the active UUID set for a Claude session (streaming, on-demand).

    Claude writes ``last-prompt.leafUuid`` checkpoints; records appended after
    the latest checkpoint extend or replace that active branch immediately,
    before Claude necessarily writes another marker. Older linear files are
    projected only when they have one unambiguous leaf; otherwise callers retain
    the legacy linear transcript. Compaction boundaries are bridged via
    ``logicalParentUuid``; off-chain records of an active response and
    off-chain parallel ``tool_result`` records answering active ``tool_use``s
    are re-admitted.
    """
    parents: dict[str, str | None] = {}
    explicit_leaf: str | None = None
    post_checkpoint_leaf: str | None = None
    unlinked_message = False
    tool_use_by_uuid: dict[str, set[str]] = {}
    tool_result_by_uuid: dict[str, set[str]] = {}
    response_id_by_uuid: dict[str, str] = {}
    try:
        for file_path in files:
            with open_text(file_path) as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(entry, dict) or entry.get("sessionId") != session_id:
                        continue
                    entry_type = entry.get("type")
                    if entry_type == "last-prompt" and isinstance(entry.get("leafUuid"), str):
                        explicit_leaf = entry["leafUuid"]
                        post_checkpoint_leaf = None
                    entry_id = entry.get("uuid")
                    if isinstance(entry_id, str) and entry_id:
                        parents[entry_id] = _record_parent(entry)
                        if (
                            explicit_leaf is not None
                            and entry_type != "last-prompt"
                            and entry.get("isSidechain") is not True
                        ):
                            post_checkpoint_leaf = entry_id
                        entry_msg = _transcript_message(entry)
                        uses, results = _content_tool_ids(entry_msg)
                        if uses:
                            tool_use_by_uuid[entry_id] = uses
                        if results:
                            tool_result_by_uuid[entry_id] = results
                        response_id = _response_id(entry_msg)
                        if response_id:
                            response_id_by_uuid[entry_id] = response_id
                    elif _transcript_message(entry) is not None:
                        unlinked_message = True
    except OSError:
        return None

    return _active_ids_from_maps(
        parents,
        explicit_leaf,
        post_checkpoint_leaf,
        unlinked_message,
        tool_use_by_uuid,
        tool_result_by_uuid,
        response_id_by_uuid,
    )


def _copy_candidates(sessions: dict[str, dict], roots: dict[str, str]) -> list[list[str]]:
    """Group the unmarked sessions that share a root user record.

    Only these groups are compared by :func:`_redundant_copies`; a group of one
    cannot hide anything, so it is dropped here.
    """
    branched = {s["forked_from"] for s in sessions.values() if s["forked_from"]}
    groups: dict[str, list[str]] = defaultdict(list)
    for sid, root in roots.items():
        if sessions[sid]["forked_from"] or sid in branched:
            continue
        groups[root].append(sid)
    return [sids for sids in groups.values() if len(sids) > 1]


def _session_files(source_dir: Path, session_id: str) -> list[Path]:
    """Transcript files to read for one session in a project directory.

    Claude Code writes a session to ``{sessionId}.jsonl``, so that file alone
    is read when it exists: the cost follows the session's size, not the
    directory's. A session with no file of its own (older layouts, hand-made
    files) still gets the whole-directory scan.
    """
    if _is_safe_session_id(session_id):
        own = source_dir / f"{session_id}.jsonl"
        if own.is_file():
            return [own]
    return [
        p for p in sorted(source_dir.glob("*.jsonl")) if not p.name.startswith("agent-")
    ]


def _may_mention(path: Path, needle: bytes) -> bool:
    """False only when *path* certainly does not contain the bytes *needle*.

    A raw byte search costs far less than JSON-decoding every line, so
    ``delete_session`` uses it for files it has no cached scan of. An
    unreadable file answers True and the caller parses it.
    """
    keep = len(needle) - 1
    tail = b""
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                if needle in tail + chunk:
                    return True
                tail = chunk[-keep:] if keep else b""
    except OSError:
        return True
    return False


def _redundant_copies(sessions: dict[str, dict], roots: dict[str, str]) -> set[str]:
    """Return ids of sessions to hide as redundant copies of another session.

    Sessions sharing a root user record (``roots``: session id -> uuid of a
    ``parentUuid: null`` user record) are candidates. A Claude Code
    ``/branch`` copy (its records carry ``forkedFrom``) and the session it names
    are never hidden: a branch is deliberate. Among the remaining candidates a
    session is hidden only when every record uuid it holds also appears in
    another candidate (for identical sets the newer session is kept), so a
    session with content of its own is never dropped.
    """
    groups = _copy_candidates(sessions, roots)

    def rank(sid: str) -> tuple[datetime, str]:
        ts = sessions[sid]["timestamp"] or datetime.min.replace(tzinfo=timezone.utc)
        return (ts, sid)

    hidden: set[str] = set()
    for sids in groups:
        for a in sids:
            uuids_a = sessions[a]["_parents"].keys()
            for b in sids:
                if b == a:
                    continue
                uuids_b = sessions[b]["_parents"].keys()
                if uuids_a <= uuids_b and (uuids_a != uuids_b or rank(b) > rank(a)):
                    hidden.add(a)
                    break
    return hidden


_PASTE_HASH = re.compile(r"[0-9a-f]{8,64}")


def _paste_hashes(entry: dict) -> set[str]:
    """Paste-cache hashes a ``history.jsonl`` entry references.

    Only lowercase hex is accepted, since each hash names a file in
    ``paste-cache/``.
    """
    pasted = entry.get("pastedContents")
    if not isinstance(pasted, dict):
        return set()
    return {
        value["contentHash"]
        for value in pasted.values()
        if isinstance(value, dict)
        and isinstance(value.get("contentHash"), str)
        and _PASTE_HASH.fullmatch(value["contentHash"])
    }


def _parse_timestamp(ts) -> datetime:
    """Parse a timestamp from string or epoch millis.

    Always returns a timezone-aware datetime. A parsed ISO value with no
    offset is assumed to be UTC — matching the repo convention that naive
    datetimes are treated as UTC (see ``--since``/``--until``). This keeps
    every downstream ``min``/``max``/``<`` comparison between parsed
    timestamps safe even when a single file mixes offset-bearing and
    offset-naive stamps (which otherwise raises ``TypeError: can't compare
    offset-naive and offset-aware datetimes``).
    """
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    if isinstance(ts, str):
        # Handle ISO format with or without Z
        ts = ts.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(ts)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
    return datetime.now(tz=timezone.utc)


_SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9._-]+")


def _is_safe_session_id(session_id: str) -> bool:
    """True when ``session_id`` is a single, traversal-safe path component.

    Session ids come from the ``sessionId`` field of JSONL records, so a
    corrupt or hostile transcript could carry ``../`` or an absolute path.
    Anything used to build a filesystem path (sidecar dir, per-session
    subagents dir) is gated on this: a conservative allowlist (matching how
    ``viewcache`` sanitizes) with no path separators, and not a pure-dot name
    like ``.`` / ``..`` that could still traverse.
    """
    if not session_id or _SAFE_SESSION_ID.fullmatch(session_id) is None:
        return False
    return session_id.strip(".") != ""


def _extract_project_path(project_name: str, project_dir: Path) -> str:
    """Determine actual project path from JSONL cwd fields."""
    cwd_counts: dict[str, int] = {}
    latest_ts = 0.0
    latest_cwd = None

    if not project_dir.is_dir():
        return project_name.replace("-", "/")

    for jsonl_file in project_dir.glob("*.jsonl"):
        if jsonl_file.name.startswith("agent-"):
            continue
        try:
            with open_text(jsonl_file) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if not isinstance(entry, dict):
                            continue
                        cwd = entry.get("cwd")
                        if cwd and isinstance(cwd, str):
                            cwd_counts[cwd] = cwd_counts.get(cwd, 0) + 1
                            ts = entry.get("timestamp")
                            if ts:
                                t = _parse_timestamp(ts).timestamp()
                                if t > latest_ts:
                                    latest_ts = t
                                    latest_cwd = cwd
                    except (json.JSONDecodeError, ValueError):
                        continue
        except OSError:
            continue

    return _choose_project_path(project_name, cwd_counts, latest_cwd)


def _choose_project_path(
    project_name: str, cwd_counts: dict[str, int], latest_cwd: str | None
) -> str:
    """Pick a project path from per-cwd record counts and the most recent cwd."""
    if not cwd_counts:
        return project_name.replace("-", "/")

    if len(cwd_counts) == 1:
        return next(iter(cwd_counts))

    # Multiple cwds — prefer most recent if it has reasonable usage
    if latest_cwd:
        max_count = max(cwd_counts.values())
        if cwd_counts.get(latest_cwd, 0) >= max_count * 0.25:
            return latest_cwd

    # Fall back to most frequent
    return max(cwd_counts, key=cwd_counts.get)


def _display_name_from_path(project_path: str) -> str:
    """Generate a short display name from a project path."""
    return Path(project_path).name or project_path


def load_loose_session(path: Path) -> tuple[SessionMeta, list[Message]]:
    """Build ``(SessionMeta, messages)`` from a single loose Claude ``.jsonl``.

    For archived or copied transcripts that live outside
    ``~/.claude/projects`` and therefore have no index entry. Assumes Claude
    Code JSONL format.

    The session id is read from the first ``sessionId`` seen *inside* the file
    (not the filename), so a renamed archive still resolves — this matches the
    ``sessionId`` filter in :meth:`ClaudeProvider.get_messages`. If the file
    holds more than one session, the first wins and the others' records are
    filtered out downstream.

    Raises ``ValueError`` when no parseable record carrying a ``sessionId`` is
    found (empty or non-Claude file).
    """
    session_id: str | None = None
    cwd_counts: dict[str, int] = {}
    min_ts: datetime | None = None
    max_ts: datetime | None = None
    model: str | None = None
    message_count = 0
    input_tokens = 0
    output_tokens = 0
    cumulative_input_tokens = 0
    summary: str | None = None
    last_user_message: str | None = None
    has_dialogue = False
    commands: list[str] = []

    try:
        with open_text(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                sid = entry.get("sessionId")
                if sid and session_id is None:
                    session_id = sid
                # Only aggregate metadata for the primary session's records.
                if sid and sid != session_id:
                    continue

                cwd = entry.get("cwd")
                if cwd:
                    cwd_counts[cwd] = cwd_counts.get(cwd, 0) + 1

                ts = entry.get("timestamp")
                if ts:
                    parsed = _parse_timestamp(ts)
                    if min_ts is None or parsed < min_ts:
                        min_ts = parsed
                    if max_ts is None or parsed > max_ts:
                        max_ts = parsed

                if entry.get("type") == "summary" and entry.get("summary"):
                    summary = entry["summary"]

                msg = _transcript_message(entry)
                if not msg:
                    continue

                role = msg.get("role")
                message_count += 1

                if role == "assistant":
                    if msg.get("model"):
                        model = msg["model"]
                    usage = msg.get("usage")
                    if usage:
                        turn_input = (
                            usage.get("input_tokens", 0)
                            + usage.get("cache_creation_input_tokens", 0)
                            + usage.get("cache_read_input_tokens", 0)
                        )
                        input_tokens = turn_input
                        cumulative_input_tokens += turn_input
                        output_tokens += usage.get("output_tokens", 0)

                dialogue, command = _record_activity(msg, _is_meta(entry))
                has_dialogue = has_dialogue or dialogue
                if command:
                    commands.append(command)
                if role == "user":
                    text = _prompt_text(_extract_text(msg.get("content", "")), _is_meta(entry))
                    if text:
                        last_user_message = text
    except OSError as exc:
        raise ValueError(f"cannot read transcript file: {exc}") from exc

    if session_id is None:
        raise ValueError("no Claude transcript records with a sessionId found")

    summary = _session_title(
        summary, last_user_message, commands, has_dialogue, path.stem
    )

    if cwd_counts:
        project_path = max(cwd_counts, key=cwd_counts.get)
    else:
        project_path = str(path.parent)

    timestamp = max_ts or datetime.fromtimestamp(
        path.stat().st_mtime, tz=timezone.utc
    )

    meta = SessionMeta(
        id=session_id,
        project_path=project_path,
        provider=Provider.CLAUDE,
        summary=summary,
        timestamp=timestamp,
        start_timestamp=min_ts,
        message_count=message_count,
        model=model,
        source_path=str(path),
        input_tokens=input_tokens or None,
        output_tokens=output_tokens or None,
        cumulative_input_tokens=cumulative_input_tokens or None,
        is_empty=not has_dialogue,
    )
    messages = ClaudeProvider().get_messages(meta)
    return meta, messages


def _rewrite_cwd_in_jsonl(jsonl_file: Path, old_path: str, new_path: str) -> bool:
    """Rewrite exact cwd matches in a Claude JSONL file. Returns True if modified."""
    output: list[str] = []
    modified = False

    with open_exact(jsonl_file) as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                output.append(line)
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                output.append(line)
                continue

            if isinstance(entry, dict) and entry.get("cwd") == old_path:
                entry["cwd"] = new_path
                line = dump_line(entry, line)
                modified = True
            output.append(line)

    if not modified:
        return False

    replace_file(jsonl_file, output, ".jsonl.tmp")
    return True


def _agent_id_from_path(path: Path) -> str:
    """Extract the agent id from an ``agent-{id}.jsonl`` filename stem."""
    stem = path.stem
    return stem[len("agent-"):] if stem.startswith("agent-") else stem


def _read_agent_sidecar(agent_file: Path) -> dict | None:
    """Read the optional ``agent-{id}.meta.json`` sidecar next to an agent file.

    Returns the parsed ``{agentType, isFork, description, toolUseId}`` dict, or
    None when there is no sidecar (or it cannot be read/parsed).
    """
    sidecar = agent_file.parent / (agent_file.stem + ".meta.json")
    try:
        with open_text(sidecar) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _user_text_message(role: str, ts: datetime, text: str, is_meta: bool) -> Message:
    """Build a text ``Message``, classifying hidden user text and commands."""
    if role == "user" and not is_meta:
        command = _command_display(text)
        if command is not None:
            return Message(role=role, content=command, timestamp=ts, content_type="text")
    is_sys = role == "user" and (is_meta or _is_system_message(text))
    return Message(
        role=role,
        content=text,
        timestamp=ts,
        is_system=is_sys,
        content_type="text",
    )


def _blocks_to_messages(
    role: str,
    ts: datetime,
    raw_content,
    tool_id_map: dict[str, str],
    is_meta: bool = False,
) -> list[Message]:
    """Turn one record's ``message.content`` into a list of :class:`Message`.

    Shared by the main-session loader (:meth:`ClaudeProvider.get_messages`)
    and the single-pass sub-agent loader (:func:`_parse_agent_file`) so both
    parse content blocks identically. ``tool_id_map`` is threaded across
    records so ``tool_result`` blocks can resolve the spawning tool's name.
    """
    out: list[Message] = []
    if isinstance(raw_content, str):
        if not raw_content.strip():
            return out
        out.append(_user_text_message(role, ts, raw_content, is_meta))
        return out
    if not isinstance(raw_content, list):
        return out

    for block in raw_content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type", "")

        if btype == "text":
            text = block.get("text", "")
            if not text.strip():
                continue
            out.append(_user_text_message(role, ts, text, is_meta))

        elif btype == "thinking":
            thinking_text = block.get("thinking", "")
            if not thinking_text.strip():
                continue
            out.append(Message(
                role="assistant",
                content="",
                timestamp=ts,
                thinking=thinking_text,
                content_type="thinking",
            ))

        elif btype == "tool_use":
            name = block.get("name", "")
            tool_id = block.get("id", "")
            if tool_id and name:
                tool_id_map[tool_id] = name
            inp = block.get("input", {})
            out.append(Message(
                role="assistant",
                content="",
                timestamp=ts,
                tool_name=name,
                tool_input=json.dumps(inp, indent=2),
                content_type="tool_use",
            ))

        elif btype == "tool_result":
            tool_id = block.get("tool_use_id", "")
            resolved_name = tool_id_map.get(tool_id, "")
            result_content = block.get("content", "")
            if isinstance(result_content, list):
                parts = []
                for part in result_content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        parts.append(part.get("text", ""))
                result_str = "\n".join(parts)
            else:
                result_str = str(result_content) if result_content else ""
            out.append(Message(
                role="tool",
                content="",
                timestamp=ts,
                tool_name=resolved_name,
                tool_output=result_str,
                content_type="tool_result",
            ))
    return out


def _probe_agent_session_id(
    agent_file: Path, *, max_records: int = 5, max_lines: int = 50
) -> str | None:
    """Cheaply read the internal (parent) ``sessionId`` from a file's head.

    Legacy layouts (b/c) attribute an agent file to a session by its internal
    ``sessionId``. Reading a whole file just to learn it belongs to a
    *different* session is wasteful when a project holds many legacy agent
    files, so we probe only the head: the first ``sessionId`` seen within the
    first ``max_records`` object records (or ``max_lines`` physical lines).

    Tradeoff: an agent file whose early records omit ``sessionId`` (rare —
    records normally carry it) is reported as ``None`` and treated as a
    non-match rather than parsed in full. Legacy layouts accept that miss to
    keep session-open latency bounded by the session, not the whole project.
    Returns the ``sessionId`` string, or ``None`` if none appears in the probe
    window. Returns ``None`` on OSError.
    """
    try:
        with open_text(agent_file) as f:
            records = 0
            for i, line in enumerate(f):
                if i >= max_lines or records >= max_records:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                records += 1
                sid = entry.get("sessionId")
                if sid:
                    return sid
    except OSError as exc:
        note(exc)
        return None
    return None


def _parse_agent_file(agent_file: Path) -> tuple[dict, list[Message]] | None:
    """Single-pass read of an ``agent-*.jsonl``: aggregate meta + messages.

    Reads the file exactly once, building both the scan metadata (internal
    parent ``session_id``, ``message_count``, ``output_tokens``, earliest
    ``first_timestamp``, ``first_user_text``) and the parsed interior
    :class:`Message` list. This replaces the old two-pass approach (scan, then
    reopen and reparse for messages).

    No ``sessionId`` filter is applied: an agent file is a single sub-agent
    thread by construction, so every record with a ``message`` field belongs
    to it — including older forks whose records carry no internal ``sessionId``
    at all. Non-dict JSON lines, string ``message`` fields, and non-dict
    ``usage`` are skipped defensively. Returns ``None`` on OSError.
    """
    session_id: str | None = None
    message_count = 0
    output_tokens = 0
    first_ts: datetime | None = None
    first_user_text: str | None = None
    messages: list[Message] = []
    tool_id_map: dict[str, str] = {}
    pending_command: Message | None = None

    try:
        with open_text(agent_file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                sid = entry.get("sessionId")
                if sid and session_id is None:
                    session_id = sid

                raw_ts = entry.get("timestamp")
                msg_ts = _parse_timestamp(raw_ts)
                if raw_ts and (first_ts is None or msg_ts < first_ts):
                    first_ts = msg_ts

                msg = _transcript_message(entry)
                if msg is None:
                    continue
                message_count += 1

                role = msg.get("role", "")
                if role == "assistant":
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        output_tokens += usage.get("output_tokens", 0)
                elif role == "user" and first_user_text is None:
                    text = _prompt_text(_extract_text(msg.get("content", "")), _is_meta(entry))
                    if text:
                        first_user_text = text

                new = _blocks_to_messages(
                    role, msg_ts, msg.get("content", ""), tool_id_map, _is_meta(entry)
                )
                pending_command = _update_pending_command(
                    pending_command, msg, _is_meta(entry), new
                )
                messages.extend(new)
    except OSError as exc:
        note(exc)
        return None

    messages.sort(
        key=lambda m: m.timestamp or datetime.min.replace(tzinfo=timezone.utc)
    )
    scan = {
        "session_id": session_id,
        "message_count": message_count,
        "output_tokens": output_tokens,
        "first_timestamp": first_ts,
        "first_user_text": first_user_text,
    }
    return scan, messages


def _meta_from_scan(
    agent_file: Path,
    scan: dict,
    sidecar_data: dict | None,
    workflow_id: str | None = None,
) -> SubagentMeta:
    """Build a :class:`SubagentMeta` from parsed scan metadata + optional sidecar.

    Description falls back to the first user message text (first 80 chars) when
    the sidecar has none. ``workflow_id`` is set for Workflow-tool sub-agents
    (transcripts under ``subagents/workflows/{workflow_id}/``).
    """
    description = None
    agent_type = None
    is_fork = False
    tool_use_id = None
    if sidecar_data:
        description = sidecar_data.get("description")
        agent_type = sidecar_data.get("agentType")
        is_fork = bool(sidecar_data.get("isFork", False))
        tool_use_id = sidecar_data.get("toolUseId")

    if not description and scan["first_user_text"]:
        text = scan["first_user_text"]
        description = text[:80] + "..." if len(text) > 80 else text

    return SubagentMeta(
        agent_id=_agent_id_from_path(agent_file),
        file_path=str(agent_file),
        description=description,
        agent_type=agent_type,
        is_fork=is_fork,
        tool_use_id=tool_use_id,
        first_timestamp=scan["first_timestamp"],
        message_count=scan["message_count"],
        output_tokens=scan["output_tokens"] or None,
        workflow_id=workflow_id,
    )


def _load_agent_file(
    agent_file: Path, sidecar_data: dict | None, workflow_id: str | None = None
) -> tuple[SubagentMeta, list[Message]] | None:
    """Parse one agent file into ``(SubagentMeta, interior messages)`` in one pass."""
    parsed = _parse_agent_file(agent_file)
    if parsed is None:
        return None
    scan, messages = parsed
    return _meta_from_scan(agent_file, scan, sidecar_data, workflow_id), messages


class ClaudeProvider(SessionProvider):
    """Provider for Claude Code sessions."""

    def __init__(self, base_dir: Path | None = None, host: str | None = None,
                 cache=None) -> None:
        self._path_to_dir: dict[str, Path] = {}
        self._base_dir = base_dir
        self.host = host
        # Optional SessionCache: lets discover_projects reuse per-file scans.
        self._cache = cache if hasattr(cache, "get_file_scan") else None

    @property
    def _claude_dir(self) -> Path:
        """Resolve the .claude dir, deferring to the module constant in local mode."""
        return CLAUDE_DIR if self._base_dir is None else self._base_dir / ".claude"

    @property
    def _projects_dir(self) -> Path:
        return PROJECTS_DIR if self._base_dir is None else self._base_dir / ".claude" / "projects"

    @property
    def _history_file(self) -> Path:
        return HISTORY_FILE if self._base_dir is None else self._claude_dir / "history.jsonl"

    def discover_projects(self) -> Iterator[tuple[str, str]]:
        """Yield (project_path, display_name) for each Claude project."""
        projects_dir = self._projects_dir
        if not projects_dir.is_dir():
            return

        from sesh.cache import load_project_paths, save_project_paths

        cached_paths = load_project_paths()
        updated = False

        for entry in sorted(projects_dir.iterdir()):
            if not entry.is_dir():
                continue
            project_name = entry.name

            try:
                dir_mtime = entry.stat().st_mtime
            except OSError:
                continue

            cached = cached_paths.get(project_name)
            if cached and cached.get("mtime") == dir_mtime:
                project_path = cached["path"]
            else:
                try:
                    project_path = (
                        self._project_path_from_scans(project_name, entry)
                        if self._cache is not None
                        else _extract_project_path(project_name, entry)
                    )
                except Exception as exc:
                    print(f"sesh: skipped {entry}: {type(exc).__name__}: {exc}", file=sys.stderr)
                    continue
                cached_paths[project_name] = {"path": project_path, "mtime": dir_mtime}
                updated = True

            self._path_to_dir[project_path] = entry
            display_name = _display_name_from_path(project_path)
            yield project_path, display_name

        if updated:
            save_project_paths(cached_paths)

    def get_sessions(self, project_path: str, cache=None) -> list[SessionMeta]:
        """Return sessions for a project, minus redundant copies (_redundant_copies)."""
        project_dir = self._find_project_dir(project_path)
        if not project_dir:
            return []

        if cache:
            cached = cache.get_sessions_for_dir(str(project_dir))
            if cached is not None:
                return cached

        sessions = None
        if cache and hasattr(cache, "get_file_scan"):
            sessions = self._parse_sessions_per_file(project_dir, project_path, cache)
        if sessions is None:
            sessions = self._parse_sessions(project_dir, project_path)

        if cache:
            cache.put_sessions_for_dir(str(project_dir), sessions)

        return sessions

    def get_messages(self, session: SessionMeta) -> list[Message]:
        """Load messages on the active Claude conversation branch."""
        if not session.source_path:
            return []

        messages: list[Message] = []
        source_dir = Path(session.source_path)
        tool_id_map: dict[str, str] = {}  # tool_use_id -> tool_name

        # source_path points to the project directory: read the session's own
        # file, or every JSONL file when it has none (_session_files).
        # When it points straight at one file (loose/archived transcript), use
        # that file as-is — including explicitly passed ``agent-*.jsonl`` — and
        # only skip sidechain files when scanning a directory.
        if source_dir.is_dir():
            jsonl_files = _session_files(source_dir, session.id)
        else:
            jsonl_files = [source_dir]

        active_ids = _claude_active_ids(jsonl_files, session.id)
        pending_command: Message | None = None
        prompts: list[Message] = []  # distinct system prompts, in file order
        request_log = RequestLog()
        # Request ids named by assistant records: all of them, and those on
        # the active branch. A request named only off-branch was rewound.
        request_refs: set[str] = set()
        active_refs: set[str] = set()
        found = False
        for jsonl_file in jsonl_files:
            try:
                with open_text(jsonl_file) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(entry, dict):
                            continue

                        if entry.get("sessionId") != session.id:
                            continue
                        found = True
                        if entry.get("type") == "api-request-shape":
                            text = _shape_system_text(entry)
                            if text and (not prompts or prompts[-1].content != text):
                                prompts.append(system_prompt_message(
                                    text, _parse_timestamp(entry.get("timestamp"))
                                ))
                            continue
                        if request_log.add(entry):
                            continue
                        request_ref = entry.get("requestRef")
                        if isinstance(request_ref, str):
                            request_refs.add(request_ref)
                        if active_ids is not None and entry.get("uuid") not in active_ids:
                            continue
                        if isinstance(request_ref, str):
                            active_refs.add(request_ref)

                        msg = _transcript_message(entry)
                        if msg is None:
                            continue

                        role = msg.get("role", "")
                        ts = _parse_timestamp(entry.get("timestamp"))
                        new = _blocks_to_messages(
                            role, ts, msg.get("content", ""), tool_id_map, _is_meta(entry)
                        )
                        pending_command = _update_pending_command(
                            pending_command, msg, _is_meta(entry), new
                        )
                        messages.extend(new)
            except OSError as exc:
                note(exc)
                continue
        if not found:
            note("no transcript with this session's records")

        # The first request is logged after the prompt that caused it, so the
        # first system prompt is placed ahead of everything rather than sorted;
        # a later, changed prompt sorts in at the request that first used it.
        messages.extend(prompts[1:])
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        keyed = [(m.timestamp or epoch, 0, m) for m in messages]
        keyed.extend(_injected_messages(
            request_log.injected(request_refs - active_refs), messages
        ))
        keyed.sort(key=lambda item: item[:2])
        return prompts[:1] + [m for _, _, m in keyed]

    def _workflow_subagent_files(
        self, subagents_dir: Path
    ) -> Iterator[tuple[Path, dict | None, bool, str | None]]:
        """Yield Workflow-tool agent files under ``{subagents}/workflows/``.

        Layout ``{subagents}/workflows/{workflowId}/agent-*.jsonl`` (only under
        the current per-session layout — no legacy variants). Workflow agents
        are grouped by workflow id (dirs sorted), each group sorted like the
        existing glob-sort. Each workflow dir name is gated on the same
        traversal-safe allowlist as session/agent ids so a hostile
        ``../`` dir can't escape the subagents tree; the sidecar is honored.
        """
        workflows_dir = subagents_dir / "workflows"
        if not workflows_dir.is_dir():
            return
        for wf_dir in sorted(workflows_dir.iterdir()):
            if not wf_dir.is_dir() or not _is_safe_session_id(wf_dir.name):
                continue
            for agent_file in sorted(wf_dir.glob("agent-*.jsonl")):
                yield agent_file, _read_agent_sidecar(agent_file), False, wf_dir.name

    def _subagent_files(
        self, session: SessionMeta
    ) -> Iterator[tuple[Path, dict | None, bool, str | None]]:
        """Yield ``(agent_file, sidecar_data, needs_probe, workflow_id)`` per layout.

        ``needs_probe`` is True for legacy layouts (b/c) that have no sidecar and
        must be attributed to this session by their internal parent
        ``sessionId`` — callers probe the head cheaply and skip non-matching
        files without a full read. ``workflow_id`` is set only for Workflow-tool
        agents (layout d). The current per-session layouts (a/d) are gated on a
        traversal-safe ``session.id`` so a hostile id can't glob outside the
        project dir. Ordering: top-level agents first (existing order preserved),
        then workflow agents grouped by workflow id.
        """
        source = Path(session.source_path)

        if source.is_dir():
            project_dir = source

            # (a) current layout: per-session subagents dir, sidecar honored.
            if _is_safe_session_id(session.id):
                current = project_dir / session.id / "subagents"
                if current.is_dir():
                    for agent_file in sorted(current.glob("agent-*.jsonl")):
                        yield agent_file, _read_agent_sidecar(agent_file), False, None
                    # (d) Workflow-tool agents, one level deeper. Grouped after
                    # the top-level agents so ordering stays deterministic.
                    yield from self._workflow_subagent_files(current)

            # (b) legacy: project-level subagents dir, internal sessionId probe.
            legacy = project_dir / "subagents"
            if legacy.is_dir():
                for agent_file in sorted(legacy.glob("agent-*.jsonl")):
                    yield agent_file, None, True, None

            # (c) oldest: agent files loose in the project dir, same probe.
            for agent_file in sorted(project_dir.glob("agent-*.jsonl")):
                yield agent_file, None, True, None
        elif _is_safe_session_id(session.id):
            # Loose/archived transcript: only the current per-session layout,
            # relative to the file's own directory. Keep it simple.
            current = source.parent / session.id / "subagents"
            if current.is_dir():
                for agent_file in sorted(current.glob("agent-*.jsonl")):
                    yield agent_file, _read_agent_sidecar(agent_file), False, None
                yield from self._workflow_subagent_files(current)

    def load_subagents(
        self, session: SessionMeta
    ) -> list[tuple[SubagentMeta, list[Message]]]:
        """Discover and load every sub-agent thread, one pass per file.

        Reads each ``agent-*.jsonl`` exactly once, building its
        :class:`SubagentMeta` and parsed interior messages together (replacing
        the old discover-then-reload double read). Legacy layouts (b/c) are
        probed cheaply for the internal parent ``sessionId`` and skipped
        without a full read when they belong to a different session.

        Lazy and defensive: swallows per-file parse errors; results are sorted
        by ``first_timestamp``.
        """
        if not session.source_path:
            return []

        results: list[tuple[SubagentMeta, list[Message]]] = []
        for agent_file, sidecar, needs_probe, workflow_id in self._subagent_files(session):
            if needs_probe and _probe_agent_session_id(agent_file) != session.id:
                continue
            loaded = _load_agent_file(agent_file, sidecar, workflow_id)
            if loaded is not None:
                results.append(loaded)

        results.sort(
            key=lambda pair: pair[0].first_timestamp
            or datetime.min.replace(tzinfo=timezone.utc)
        )
        return results

    def discover_subagents(self, session: SessionMeta) -> list[SubagentMeta]:
        """Sub-agent metadata (meta-only) across all on-disk layouts.

        Shares :meth:`load_subagents`' single-pass parsing and drops the
        interior messages; use ``load_subagents`` directly when the messages
        are also needed (view/export/TUI) to avoid re-reading files.
        """
        return [meta for meta, _ in self.load_subagents(session)]

    def get_subagent_messages(
        self, session: SessionMeta, meta: SubagentMeta
    ) -> list[Message]:
        """Load parsed messages for one sub-agent transcript.

        Single-pass parse of the agent file with no ``sessionId`` filter — an
        agent file is a single-thread transcript, so every record with a
        ``message`` field belongs to it (older forks may carry no internal
        ``sessionId`` at all). Records without a ``message`` field (e.g.
        ``fork-context-ref``) are skipped.
        """
        parsed = _parse_agent_file(Path(meta.file_path))
        return parsed[1] if parsed is not None else []

    def count_subagents(self, session_id: str, project_dir: Path) -> int:
        """Cheap sub-agent count for tree badges — current layout only, no reads.

        Counts both top-level agents (``subagents/agent-*.jsonl``) and
        Workflow-tool agents one level deeper
        (``subagents/workflows/*/agent-*.jsonl``). Both are cheap globs.
        """
        if not _is_safe_session_id(session_id):
            return 0
        subdir = project_dir / session_id / "subagents"
        if not subdir.is_dir():
            return 0
        return len(list(subdir.glob("agent-*.jsonl"))) + len(
            list(subdir.glob("workflows/*/agent-*.jsonl"))
        )

    def delete_history(
        self, session: SessionMeta, dry_run: bool = False
    ) -> HistoryReport:
        """Remove the session's prompts from ``~/.claude/history.jsonl``.

        Legacy entries without a ``sessionId`` cannot be attributed and are
        kept.  Long pastes live out of line in ``paste-cache/{contentHash}.txt``;
        a paste file goes too once no surviving entry references its hash
        (hashes are content-addressed, so sessions can share one).
        """
        history = self._history_file
        dropped_hashes: set[str] = set()
        kept_hashes: set[str] = set()

        # A retry (history appended mid-rewrite) re-runs ``drop`` over the
        # whole file; letting the sets accumulate only errs toward keeping.
        def drop(entry: dict) -> bool:
            hashes = _paste_hashes(entry)
            if entry.get("sessionId") == session.id:
                dropped_hashes.update(hashes)
                return True
            kept_hashes.update(hashes)
            return False

        removed = remove_jsonl_entries(history, drop, dry_run=dry_run)
        report = HistoryReport()
        if not removed:
            return report
        report.removed[str(history)] = removed

        paste_dir = self._claude_dir / "paste-cache"
        for content_hash in sorted(dropped_hashes - kept_hashes):
            paste_file = paste_dir / f"{content_hash}.txt"
            if not paste_file.is_file():
                continue
            if not dry_run:
                paste_file.unlink(missing_ok=True)
            report.files_removed.append(str(paste_file))
        return report

    def live_session_id(self, process: LiveProcess) -> str | None:
        """Read the session a running ``claude`` process holds.

        Claude Code keeps ``~/.claude/sessions/{pid}.json`` for each live
        process and rewrites its ``sessionId`` when the session changes
        inside the app, so this stays right after ``/clear`` or ``/resume``.
        The file can outlive its process, and pids are reused: a record
        whose ``startedAt`` is not near this process's start time belongs to
        an earlier process and is ignored.
        """
        path = self._claude_dir / "sessions" / f"{process.pid}.json"
        try:
            with open_text(path) as f:
                record = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("pid") != process.pid:
            return None
        session_id = record.get("sessionId")
        if not isinstance(session_id, str) or not _is_safe_session_id(session_id):
            return None
        started_at = record.get("startedAt")
        if process.start is not None and isinstance(started_at, (int, float)):
            if abs(started_at / 1000 - process.start) > _LIVE_RECORD_START_TOLERANCE:
                return None
        return session_id

    def delete_session(self, session: SessionMeta) -> None:
        """Delete a Claude session by removing its lines from JSONL files."""
        source_dir = Path(session.source_path)
        if not source_dir.is_dir():
            return

        # Every file is still a candidate (a session's records are removed
        # wherever they sit), but most hold other sessions and are skipped
        # unread: a file whose cached scan is current (same mtime and size)
        # lists the session ids it holds, and a file with no current scan gets a
        # byte search for the id. Ids outside the safe allowlist could be
        # written with JSON escapes, so those keep the full parse.
        cache = self._cache
        if cache is None:
            from sesh.cache import SessionCache

            cache = SessionCache()
        needle = session.id.encode() if _is_safe_session_id(session.id) else None
        for jsonl_file in source_dir.glob("*.jsonl"):
            if jsonl_file.name.startswith("agent-"):
                continue
            scan = cache.get_file_scan(str(jsonl_file))
            if scan is not None:
                if session.id not in scan.get("ids", ()):
                    continue
            elif needle is not None and not _may_mention(jsonl_file, needle):
                continue
            try:
                kept: list[str] = []
                removed_any = False
                # True once a kept line could belong to another session: a
                # record with its own sessionId, or one we cannot parse.
                keeps_other_content = False
                with open_exact(jsonl_file) as f:
                    for line in f:
                        stripped = line.strip()
                        if not stripped:
                            kept.append(line)
                            continue
                        try:
                            entry = json.loads(stripped)
                        except json.JSONDecodeError:
                            entry = None
                        if isinstance(entry, dict):
                            if entry.get("sessionId") == session.id:
                                removed_any = True
                                continue
                            if entry.get("sessionId"):
                                keeps_other_content = True
                        else:
                            keeps_other_content = True
                        kept.append(line)

                if not removed_any:
                    continue

                # Records without a sessionId (file-history-snapshot) are
                # bookkeeping for the session being deleted. Left behind, they
                # form a transcript-less stub that sesh never lists and that
                # backups copy over the real transcript.
                if not keeps_other_content:
                    jsonl_file.unlink()
                else:
                    replace_file(jsonl_file, kept, ".jsonl.tmp")
            except OSError:
                continue

        # Remove the per-session sidecar dir (subagents + tool-results).
        # session.id comes from JSONL records, so a corrupt/hostile transcript
        # could carry ``../`` or an absolute path — never rmtree an
        # id-derived path unsanitized. Require: a traversal-safe id, a real
        # (non-symlink) directory, and a resolved parent that is exactly the
        # project dir, so nothing outside the project can be deleted.
        sidecar_dir = source_dir / session.id
        if (
            _is_safe_session_id(session.id)
            and sidecar_dir.is_dir()
            and not sidecar_dir.is_symlink()
            and sidecar_dir.resolve().parent == source_dir.resolve()
        ):
            shutil.rmtree(sidecar_dir, ignore_errors=True)

        # Remove legacy agent files (layouts b/c) belonging to this session,
        # identified by their internal (parent) sessionId (cheap head probe).
        for base in (source_dir / "subagents", source_dir):
            if not base.is_dir():
                continue
            for agent_file in base.glob("agent-*.jsonl"):
                if _probe_agent_session_id(agent_file) == session.id:
                    try:
                        agent_file.unlink()
                    except OSError:
                        continue

    def move_project(self, old_path: str, new_path: str) -> MoveReport:
        """Update Claude metadata when a project path changes."""
        projects_dir = self._projects_dir
        old_encoded = encode_claude_path(old_path)
        new_encoded = encode_claude_path(new_path)
        old_dir = projects_dir / old_encoded
        new_dir = projects_dir / new_encoded

        files_modified = 0
        dirs_renamed = 0
        target_dir: Path | None = None

        if old_dir.is_dir():
            if new_dir.exists():
                return MoveReport(
                    provider=Provider.CLAUDE,
                    success=False,
                    error=f"Target Claude project directory already exists: {new_dir}",
                )
            try:
                old_dir.rename(new_dir)
                dirs_renamed = 1
            except OSError as exc:
                return MoveReport(
                    provider=Provider.CLAUDE,
                    success=False,
                    error=f"Failed to rename Claude project directory: {exc}",
                )
            target_dir = new_dir
        elif new_dir.is_dir():
            target_dir = new_dir
        else:
            return MoveReport(provider=Provider.CLAUDE, success=True)

        try:
            for jsonl_file in target_dir.glob("*.jsonl"):
                if jsonl_file.name.startswith("agent-"):
                    continue
                if _rewrite_cwd_in_jsonl(jsonl_file, old_path, new_path):
                    files_modified += 1

            # Also rewrite cwd inside sub-agent files across all layouts,
            # including Workflow-tool agents one level deeper
            # (``{sessionId}/subagents/workflows/{wf}/agent-*.jsonl``).
            for pattern in (
                "agent-*.jsonl",
                "subagents/*.jsonl",
                "*/subagents/*.jsonl",
                "*/subagents/workflows/*/agent-*.jsonl",
            ):
                for jsonl_file in target_dir.glob(pattern):
                    if _rewrite_cwd_in_jsonl(jsonl_file, old_path, new_path):
                        files_modified += 1
        except OSError as exc:
            return MoveReport(
                provider=Provider.CLAUDE,
                success=False,
                files_modified=files_modified,
                dirs_renamed=dirs_renamed,
                error=f"Failed updating Claude JSONL metadata: {exc}",
            )

        self._path_to_dir.pop(old_path, None)
        self._path_to_dir[new_path] = target_dir

        return MoveReport(
            provider=Provider.CLAUDE,
            success=True,
            files_modified=files_modified,
            dirs_renamed=dirs_renamed,
        )

    def _find_project_dir(self, project_path: str) -> Path | None:
        """Find the Claude project directory for a given project path."""
        if project_path in self._path_to_dir:
            return self._path_to_dir[project_path]

        projects_dir = self._projects_dir
        if not projects_dir.is_dir():
            return None

        for entry in projects_dir.iterdir():
            if not entry.is_dir():
                continue
            resolved = _extract_project_path(entry.name, entry)
            if resolved == project_path:
                self._path_to_dir[project_path] = entry
                return entry

        return None

    def _parse_sessions(self, project_dir: Path, project_path: str) -> list[SessionMeta]:
        """Parse every JSONL file in a project directory to extract sessions."""
        sessions, first_user_msgs, _ = self._scan_transcripts(
            sorted(project_dir.glob("*.jsonl"))
        )
        hidden_ids = _redundant_copies(sessions, first_user_msgs)

        # Branch-sensitive fields are derived from data collected during the
        # single scan (no per-session re-read); cumulative usage intentionally
        # includes paid work on abandoned branches.
        result = []
        for sid, s in sessions.items():
            if sid in hidden_ids:
                continue
            meta = self._session_meta(s, project_dir, project_path)
            if meta is not None:
                result.append(meta)

        result.sort(key=lambda s: s.timestamp, reverse=True)
        return result

    def _scan_file(self, jsonl_file: Path, keep_uuids: bool = False) -> dict:
        """Scan one transcript file into a cacheable, JSON-serializable dict.

        ``ids`` lists every ``sessionId`` in the file. ``coupled`` marks a file
        whose records can change another file's sessions (session-less
        ``summary`` records, applied by ``leafUuid``); a directory holding one
        is parsed whole. Each session carries its finished metadata (``meta``;
        None for a session discovery skips; its ``project_path`` is blank,
        because the directory's path is chosen from all its files) plus what
        :func:`_redundant_copies` needs: ``root``, ``forked_from``, the raw
        latest ``ts``, and, only when asked for, its record ``uuids``.
        ``cwds`` / ``latest_cwd`` are the file's share of the project-path vote
        (see :func:`_extract_project_path`).
        """
        cwds: dict = {"counts": {}, "latest_ts": 0.0, "latest_cwd": None}
        sessions, roots, coupled = self._scan_transcripts([jsonl_file], cwds)
        project_dir = jsonl_file.parent
        records = []
        for sid, s in sessions.items():
            uuids = list(s["_parents"]) if keep_uuids else None
            meta = self._session_meta(s, project_dir, "")
            records.append({
                "id": sid,
                "meta": _session_to_dict(meta) if meta is not None else None,
                "root": roots.get(sid),
                "forked_from": s["forked_from"],
                "ts": s["timestamp"].isoformat() if s["timestamp"] else None,
                "uuids": uuids,
            })
        return {
            "ids": list(sessions),
            "coupled": coupled,
            "sessions": records,
            "cwds": cwds["counts"],
            "latest_cwd": [cwds["latest_ts"], cwds["latest_cwd"]],
        }

    def _cached_scan(self, jsonl_file: Path, cache) -> dict:
        """Return the file's scan, reading the file only if it changed."""
        scan = cache.get_file_scan(str(jsonl_file))
        if scan is None:
            scan = self._scan_file(jsonl_file)
            cache.put_file_scan(str(jsonl_file), scan)
        return scan

    def _project_path_from_scans(self, project_name: str, project_dir: Path) -> str:
        """:func:`_extract_project_path` from per-file scans (same vote, same order)."""
        counts: dict[str, int] = {}
        latest_ts = 0.0
        latest_cwd = None
        for jsonl_file in project_dir.glob("*.jsonl"):
            if jsonl_file.name.startswith("agent-"):
                continue
            scan = self._cached_scan(jsonl_file, self._cache)
            for cwd, n in scan["cwds"].items():
                counts[cwd] = counts.get(cwd, 0) + n
            file_ts, file_cwd = scan["latest_cwd"]
            if file_ts > latest_ts:
                latest_ts, latest_cwd = file_ts, file_cwd
        return _choose_project_path(project_name, counts, latest_cwd)

    def _parse_sessions_per_file(
        self, project_dir: Path, project_path: str, cache
    ) -> list[SessionMeta] | None:
        """Build a directory's session list from per-file scans, re-reading only
        the files that changed.

        Equivalent to :meth:`_parse_sessions` whenever no file affects another:
        returns None (the caller then parses the whole directory) when a file is
        ``coupled`` or a session id appears in more than one file.
        """
        files = [
            f for f in sorted(project_dir.glob("*.jsonl"))
            if not f.name.startswith("agent-")
        ]
        cache.prune_file_scans(str(project_dir), {f.name for f in files})

        scans: dict[Path, dict] = {}
        owner: dict[str, Path] = {}
        for f in files:
            scan = self._cached_scan(f, cache)
            if scan["coupled"]:
                return None
            for rec in scan["sessions"]:
                if rec["id"] in owner:
                    return None
                owner[rec["id"]] = f
            scans[f] = scan

        def stubs() -> tuple[dict[str, dict], dict[str, str]]:
            sessions: dict[str, dict] = {}
            roots: dict[str, str] = {}
            for scan in scans.values():
                for rec in scan["sessions"]:
                    ts = rec["ts"]
                    sessions[rec["id"]] = {
                        "forked_from": rec["forked_from"],
                        "timestamp": datetime.fromisoformat(ts) if ts else None,
                        "_parents": dict.fromkeys(rec["uuids"] or ()),
                    }
                    if rec["root"]:
                        roots[rec["id"]] = rec["root"]
            return sessions, roots

        # Record uuids are kept only for the sessions the copy check compares
        # (those sharing a root); fetch them once for files scanned without.
        sessions, roots = stubs()
        missing = {
            owner[sid]
            for sids in _copy_candidates(sessions, roots)
            for sid in sids
            if not any(
                rec["id"] == sid and rec["uuids"] is not None
                for rec in scans[owner[sid]]["sessions"]
            )
        }
        if missing:
            for f in missing:
                scans[f] = self._scan_file(f, keep_uuids=True)
                cache.put_file_scan(str(f), scans[f])
            sessions, roots = stubs()
        hidden_ids = _redundant_copies(sessions, roots)

        result = []
        for scan in scans.values():
            for rec in scan["sessions"]:
                if rec["id"] in hidden_ids or rec["meta"] is None:
                    continue
                meta = _dict_to_session(rec["meta"])
                # The file's location, not the cached copy, says where it is.
                meta.project_path = project_path
                meta.source_path = str(project_dir)
                meta.host = self.host
                meta.subagent_count = self.count_subagents(meta.id, project_dir)
                result.append(meta)

        result.sort(key=lambda s: s.timestamp, reverse=True)
        return result

    @staticmethod
    def _scan_transcripts(
        jsonl_files: list[Path],
        cwds: dict | None = None,
    ) -> tuple[dict[str, dict], dict[str, str], bool]:
        """Scan transcript files once, in order.

        Returns the per-session scan state, each session's root user record
        uuid, and whether any session-less ``summary`` record was seen. When
        *cwds* is given it is filled with the project-path vote
        (``counts`` / ``latest_ts`` / ``latest_cwd``), counted exactly as
        :func:`_extract_project_path` counts it.
        """
        sessions: dict[str, dict] = {}  # session_id -> session data
        first_user_msgs: dict[str, str] = {}  # session_id -> first user msg uuid
        pending_summaries: dict[str, str] = {}  # leafUuid -> summary (no sessionId)

        for jsonl_file in jsonl_files:
            if jsonl_file.name.startswith("agent-"):
                continue
            damaged = False
            here: set[str] = set()
            try:
                with open_text(jsonl_file) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            damaged = True
                            continue
                        if not isinstance(entry, dict):
                            continue

                        entry_type = entry.get("type", "")

                        if cwds is not None and entry.get("cwd") and isinstance(entry["cwd"], str):
                            cwd = entry["cwd"]
                            cwds["counts"][cwd] = cwds["counts"].get(cwd, 0) + 1
                            if entry.get("timestamp"):
                                try:
                                    t = _parse_timestamp(entry["timestamp"]).timestamp()
                                except ValueError:
                                    t = 0.0
                                if t > cwds["latest_ts"]:
                                    cwds["latest_ts"] = t
                                    cwds["latest_cwd"] = cwd

                        # Handle summary entries without sessionId
                        if entry_type == "summary" and entry.get("summary") and not entry.get("sessionId"):
                            leaf = entry.get("leafUuid")
                            if leaf:
                                pending_summaries[leaf] = entry["summary"]
                            continue

                        session_id = entry.get("sessionId")
                        if not session_id:
                            continue
                        here.add(session_id)

                        if session_id not in sessions:
                            sessions[session_id] = {
                                "id": session_id,
                                "summary": None,
                                "timestamp": None,
                                "start_timestamp": None,
                                "message_count": 0,
                                "model": None,
                                "last_user_message": None,
                                "cwd": entry.get("cwd"),
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "cumulative_input_tokens": 0,
                                # Active-branch reconstruction inputs, collected
                                # during THIS single scan so no per-session
                                # re-read is needed (see _collected_active_fields):
                                # uuid -> logical parent, the explicit last-prompt
                                # checkpoint, its latest appended continuation,
                                # whether any linked-message record lacked a uuid,
                                # and per-uuid branch-sensitive metadata.
                                "_parents": {},
                                "_leaf": None,
                                "_post_checkpoint_leaf": None,
                                "_unlinked": False,
                                "_records": {},
                                "_order": 0,
                                "has_dialogue": False,
                                "commands": [],
                                "custom_title": None,
                                "ai_title": None,
                                # Claude Code ``/branch`` copies the history into
                                # a new session, stamping each copied record with
                                # ``forkedFrom``; see _redundant_copies.
                                "forked_from": None,
                                "forked_at": None,
                            }

                        s = sessions[session_id]

                        # Session titles: a user ``/rename`` (or ``/branch``)
                        # writes ``custom-title``; Claude Code's generated title
                        # is ``ai-title``. The latest of each wins.
                        if entry_type == "custom-title":
                            title = entry.get("customTitle")
                            if isinstance(title, str) and title.strip():
                                s["custom_title"] = title.strip()
                        elif entry_type == "ai-title":
                            title = entry.get("aiTitle")
                            if isinstance(title, str) and title.strip():
                                s["ai_title"] = title.strip()

                        forked = entry.get("forkedFrom")
                        copied = isinstance(forked, dict)
                        if copied and s["forked_from"] is None:
                            parent_id = forked.get("sessionId")
                            if isinstance(parent_id, str) and parent_id and parent_id != session_id:
                                s["forked_from"] = parent_id

                        # Collect lineage + branch-sensitive metadata inline.
                        if entry_type == "last-prompt" and isinstance(entry.get("leafUuid"), str):
                            s["_leaf"] = entry["leafUuid"]
                            s["_post_checkpoint_leaf"] = None
                        entry_id = entry.get("uuid")
                        entry_msg = _transcript_message(entry)
                        if isinstance(entry_id, str) and entry_id:
                            s["_parents"][entry_id] = _record_parent(entry)
                            if (
                                s["_leaf"] is not None
                                and entry_type != "last-prompt"
                                and entry.get("isSidechain") is not True
                            ):
                                s["_post_checkpoint_leaf"] = entry_id
                            rec: dict = {"order": s["_order"]}
                            s["_order"] += 1
                            if isinstance(entry_msg, dict):
                                rec["msg"] = True
                                rec_role = entry_msg.get("role")
                                dialogue, command = _record_activity(
                                    entry_msg, _is_meta(entry)
                                )
                                if dialogue:
                                    rec["dialogue"] = True
                                if command:
                                    rec["command"] = command
                                if rec_role == "user":
                                    rec_text = _prompt_text(
                                        _extract_text(entry_msg.get("content", "")),
                                        _is_meta(entry),
                                    )
                                    if rec_text:
                                        rec["user_text"] = rec_text
                                elif rec_role == "assistant":
                                    if entry_msg.get("model"):
                                        rec["model"] = entry_msg["model"]
                                    rec_usage = entry_msg.get("usage")
                                    if isinstance(rec_usage, dict):
                                        rec["input"] = (
                                            rec_usage.get("input_tokens", 0)
                                            + rec_usage.get("cache_creation_input_tokens", 0)
                                            + rec_usage.get("cache_read_input_tokens", 0)
                                        )
                                uses, results = _content_tool_ids(entry_msg)
                                if uses:
                                    rec["uses"] = uses
                                if results:
                                    rec["results"] = results
                                response_id = _response_id(entry_msg)
                                if response_id:
                                    rec["response"] = response_id
                            s["_records"][entry_id] = rec
                        elif isinstance(entry_msg, dict):
                            s["_unlinked"] = True

                        # Update timestamp
                        ts = entry.get("timestamp")
                        if ts:
                            parsed = _parse_timestamp(ts)
                            if s["timestamp"] is None or parsed > s["timestamp"]:
                                s["timestamp"] = parsed
                            if s["start_timestamp"] is None or parsed < s["start_timestamp"]:
                                s["start_timestamp"] = parsed
                            if copied and (s["forked_at"] is None or parsed > s["forked_at"]):
                                s["forked_at"] = parsed

                        # Apply pending summary
                        parent_uuid = entry.get("parentUuid")
                        if parent_uuid and parent_uuid in pending_summaries and not s["summary"]:
                            s["summary"] = pending_summaries[parent_uuid]

                        # Summary entry with sessionId
                        if entry_type == "summary" and entry.get("summary"):
                            s["summary"] = entry["summary"]

                        msg = _transcript_message(entry)
                        if not msg:
                            continue

                        role = msg.get("role")
                        s["message_count"] += 1

                        # Extract model and token usage from assistant messages
                        if role == "assistant":
                            if msg.get("model"):
                                s["model"] = msg["model"]
                            usage = msg.get("usage")
                            if usage:
                                turn_input = (
                                    usage.get("input_tokens", 0)
                                    + usage.get("cache_creation_input_tokens", 0)
                                    + usage.get("cache_read_input_tokens", 0)
                                )
                                s["input_tokens"] = turn_input
                                # A branch's copied records were paid for in the
                                # original session; count only its own turns.
                                if not copied:
                                    s["cumulative_input_tokens"] += turn_input
                                    s["output_tokens"] += usage.get("output_tokens", 0)

                        # Track first user message (parentUuid is null)
                        if role == "user" and entry.get("parentUuid") is None and entry.get("uuid"):
                            first_user_msgs[session_id] = entry["uuid"]

                        dialogue, command = _record_activity(msg, _is_meta(entry))
                        if dialogue:
                            s["has_dialogue"] = True
                        if command:
                            s["commands"].append(command)

                        # Track last user-written prompt for summary fallback
                        if role == "user":
                            text = _prompt_text(
                                _extract_text(msg.get("content", "")), _is_meta(entry)
                            )
                            if text:
                                s["last_user_message"] = text

            except OSError:
                continue
            if damaged:
                for session_id in here & sessions.keys():
                    sessions[session_id]["damaged"] = True

        return sessions, first_user_msgs, bool(pending_summaries)

    def _session_meta(
        self, s: dict, project_dir: Path, project_path: str
    ) -> SessionMeta | None:
        """Finish one session's scan state into a SessionMeta (None = skipped)."""
        sid = s["id"]
        active = _collected_active_fields(s)
        if active is not None:
            s.update(active)
        summary = _session_title(
            s["custom_title"] or s["summary"] or s["ai_title"],
            s["last_user_message"],
            s["commands"],
            s["has_dialogue"],
            "New Session",
        )

        # Skip sessions that look like JSON blobs
        if summary.startswith('{ "'):
            return None

        ts = s["timestamp"] or datetime.now(tz=timezone.utc)

        return SessionMeta(
            id=sid,
            project_path=project_path,
            provider=Provider.CLAUDE,
            summary=summary,
            timestamp=ts,
            start_timestamp=s["start_timestamp"],
            message_count=s["message_count"],
            model=s["model"],
            source_path=str(project_dir),
            input_tokens=s["input_tokens"] or None,
            output_tokens=s["output_tokens"] or None,
            cumulative_input_tokens=s["cumulative_input_tokens"] or None,
            host=self.host,
            subagent_count=self.count_subagents(sid, project_dir),
            # A line that cannot be parsed may be the prompt, and `clean --empty`
            # deletes what this calls empty.
            is_empty=not s["has_dialogue"] and not s.get("damaged"),
            forked_from=s["forked_from"],
            forked_at=s["forked_at"],
        )

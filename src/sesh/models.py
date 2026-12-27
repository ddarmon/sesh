"""Data models for sesh."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum


class Provider(Enum):
    CLAUDE = "claude"
    CODEX = "codex"
    CURSOR = "cursor"
    COPILOT = "copilot"
    PI = "pi"
    GEMINI = "gemini"
    OPENCODE = "opencode"
    CLINE = "cline"
    AGY = "agy"


@dataclass
class MoveReport:
    provider: Provider
    success: bool
    files_modified: int = 0
    dirs_renamed: int = 0
    error: str | None = None


@dataclass
class Project:
    path: str
    display_name: str
    providers: set[Provider] = field(default_factory=set)
    session_count: int = 0
    latest_activity: datetime | None = None
    # Provider-specific folder names (e.g. Claude's encoded project dir name)
    claude_project_name: str | None = None
    # Set in aggregation mode to the per-host subdir name
    host: str | None = None


@dataclass
class SessionMeta:
    id: str
    project_path: str
    provider: Provider
    summary: str
    timestamp: datetime
    start_timestamp: datetime | None = None
    message_count: int = 0
    model: str | None = None
    source_path: str | None = None  # File path for on-demand message loading
    input_tokens: int | None = None              # Last turn's input context size
    output_tokens: int | None = None             # Total output across all turns
    cumulative_input_tokens: int | None = None   # Sum of all turns' inputs
    host: str | None = None  # Set in aggregation mode
    subagent_count: int = 0  # Provider-native child-agent transcripts
    # No prompt the user wrote and no real model turn (e.g. only ``/model``).
    is_empty: bool = False
    # A branch of another session (Claude Code ``/branch``): the parent's id and
    # the timestamp of the last record copied from it.
    forked_from: str | None = None
    forked_at: datetime | None = None


@dataclass
class LiveProcess:
    """A running agent CLI process, as offered to ``live_session_id``.

    ``pids`` is the process and its descendants (some CLIs keep their session
    lock under a child). ``start`` is epoch seconds, None when unknown.
    ``open_files`` are paths the process itself holds open.
    """

    pid: int
    pids: tuple[int, ...] = ()
    start: float | None = None
    argv: list[str] = field(default_factory=list)
    open_files: list[str] = field(default_factory=list)


@dataclass
class SubagentMeta:
    """Metadata for a provider-native sub-agent transcript.

    Pairs with ``list[Message]`` (loaded on demand by the provider) rather
    than carrying loaded messages itself.
    """

    agent_id: str
    file_path: str
    description: str | None = None
    agent_type: str | None = None
    is_fork: bool = False
    tool_use_id: str | None = None
    first_timestamp: datetime | None = None
    message_count: int = 0
    output_tokens: int | None = None
    # Set when the agent was spawned by the Workflow tool (its transcript lives
    # under ``subagents/workflows/{workflow_id}/``); None for ordinary sub-agents.
    workflow_id: str | None = None


@dataclass
class Message:
    role: str  # "user", "assistant", "system", "tool"
    content: str
    timestamp: datetime | None = None
    tool_name: str | None = None
    is_system: bool = False
    tool_input: str | None = None     # JSON-formatted tool arguments
    tool_output: str | None = None    # Tool result content
    thinking: str | None = None       # Extended thinking / reasoning text
    content_type: str = "text"        # "text" | "tool_use" | "tool_result" | "thinking"
    # Display name of a hidden record when the role alone does not say what it
    # is (``SYSTEM_PROMPT_LABEL``). Shown as ``Hidden · {label}``.
    label: str | None = None


SYSTEM_PROMPT_LABEL = "system prompt"


def system_prompt_message(text: str, timestamp: datetime | None = None) -> Message:
    """The system prompt a provider CLI recorded, as a hidden record.

    Shown only with hidden records on (``h`` / ``--include-hidden``) and never
    searched: nearly every session of a provider shares the same prompt.
    """
    return Message(
        role="system",
        content=text,
        timestamp=timestamp,
        is_system=True,
        label=SYSTEM_PROMPT_LABEL,
    )


def hidden_label(message: Message) -> str:
    """``Hidden · …`` heading text for a hidden record (no timestamp)."""
    return f"Hidden · {message.label or message.role}"


@dataclass
class SearchResult:
    session_id: str
    project_path: str
    provider: Provider
    matched_line: str
    file_path: str
    host: str | None = None  # Set in aggregation mode
    agent_id: str | None = None  # Set when the hit is inside a sub-agent transcript
    # Root transcript to load/delete when file_path is a child transcript.  This
    # is internal provenance; the search CLI intentionally keeps its existing
    # JSON shape and reports file_path as the file that actually matched.
    root_file_path: str | None = None
    # Filled by ``search.search_sessions`` from the session index: the
    # session's title and last-activity time (file mtime when the session is
    # not in the index), and where the query matched ("title", "content").
    title: str | None = None
    timestamp: datetime | None = None
    matched_in: tuple[str, ...] = ("content",)


def filter_messages(
    messages: list[Message],
    *,
    include_system: bool = False,
    include_tools: bool = False,
    include_tool_calls: bool = False,
    include_thinking: bool = False,
) -> list[Message]:
    """Filter messages by content_type visibility flags.

    ``include_tool_calls`` adds calls without their output, which is most of a
    tool-heavy session's text; ``include_tools`` adds both.
    """
    out = []
    for m in messages:
        if m.is_system and not include_system:
            continue
        if m.content_type in ("tool_use", "tool_result") and not include_tools:
            if not include_tool_calls or m.content_type == "tool_result":
                continue
            if m.tool_output:  # some providers keep the result on the call
                m = replace(m, tool_output=None)
        if m.content_type == "thinking" and not include_thinking:
            continue
        out.append(m)
    return out


def short_workflow_id(workflow_id: str) -> str:
    """Shorten a Workflow id for display (``wf_a1be27ca-98b`` -> ``wf_a1be27ca``).

    Workflow ids look like ``wf_{hex}-{suffix}``; the leading ``wf_{hex}`` part
    is distinctive enough for a label, so drop the trailing ``-suffix``.
    """
    return workflow_id.split("-", 1)[0] if workflow_id else workflow_id


def encode_project_path(path: str) -> str:
    """Encode a filesystem path as a provider project directory name."""
    return path.lstrip("/").replace("/", "-")


def encode_cursor_path(path: str) -> str:
    """Encode a path the way Cursor does for ``~/.cursor/projects/``.

    Cursor strips the leading ``/`` then replaces ``/`` and spaces with
    ``-``::

        /Users/me/My Project  ->  Users-me-My-Project
    """
    return path.lstrip("/").replace("/", "-").replace(" ", "-")


def encode_claude_path(path: str) -> str:
    """Encode a path the way Claude Code does for ``~/.claude/projects/``.

    Claude keeps the leading ``/`` (which becomes a leading ``-``) and
    also replaces spaces with ``-``::

        /Users/me/My Project  ->  -Users-me-My-Project
    """
    return path.replace("/", "-").replace(" ", "-")


def workspace_uri(path: str) -> str:
    """Convert an absolute path to a Cursor workspace file URI."""
    return f"file://{path}"

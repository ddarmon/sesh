# sesh

A Python + Textual TUI for browsing LLM coding sessions. Installed via
`uv tool install`.

## Build and run

```bash
# Dev mode
uv run sesh

# Install globally
uv tool install . && sesh
```

## Versioning

The package version lives in `pyproject.toml` and `src/sesh/__init__.py`,
and is mirrored in the generated editable-package entry in `uv.lock`. Keep
all three in sync by running `uv lock` after a release version bump.

Version bumps happen **once per release, not per PR**. Individual
feature/fix PRs should NOT bump the version on their own — the
in-progress version on `main` stays put until a release is cut. When
cutting a release, bump the version to cover everything merged to `main`
since the last `vX.Y.Z` tag, then tag it:

-   patch: only bug fixes since the last release
-   minor: at least one feature since the last release

This keeps each released version meaningful and avoids churn (and merge
conflicts) from every PR touching the version line.

### Commit prefixes

PR titles / squash-merge commits on `main` use a bracketed prefix. The
release bump is derived from the prefixes of all commits since the last
`vX.Y.Z` tag:

-   `[FEATURE]` — a feature → the next release is a **minor** bump
-   `[BUGFIX]` — a bug fix → **patch** bump (if no features in the range)
-   `[CHORE]` / `[DOCS]` — chores and docs → no bump on their own

So a release is **minor** if the range contains any `[FEATURE]`,
otherwise **patch** if it contains any `[BUGFIX]`. The bump and the
release tag are produced together at release time (a `/release` workflow
can automate deriving the bump, editing both version files, running the
tests, tagging, and drafting the GitHub release).

## Architecture

The app has three layers:

1.  **Providers** (`src/sesh/providers/`) -- each provider discovers
    projects, lists sessions, and loads messages on demand. All I/O is
    synchronous (run in Textual thread workers).
2.  **App** (`src/sesh/app.py`) -- Textual TUI with a `Tree` widget
    (left pane) and a card-per-message `TranscriptView`
    (`src/sesh/transcript_view.py`) in the right pane, above which a
    compact per-session details header (`app.format_session_header`) is
    shown. Message identity/composition is a pure layer in
    `src/sesh/transcript.py`, shared with the HTML viewer. Background
    discovery runs in a thread via `run_worker(thread=True)`.
3.  **Cache** (`src/sesh/cache.py`) -- JSON file at
    `~/.cache/sesh/sessions.json` keyed by source file path +
    mtime/size.

## Key conventions

-   Providers are plain classes (not registered in a global list at
    import time). The app instantiates them directly in `_discover_all`.
-   All file I/O in providers uses `open()` and line-by-line iteration.
    No file is loaded fully into memory.
-   Session messages are loaded on demand when a tree node is selected,
    never during discovery.
-   The Claude provider resolves project paths from `cwd` fields in
    JSONL entries, not from the encoded folder name.
-   System messages (commands, reminders, warmup) are tagged
    `is_system=True` ("hidden records") and hidden in the message viewer
    unless the `h` toggle / `--include-hidden` is on. For Claude, user
    records Claude Code flags `isMeta: true` (skill bodies, slash-command
    expansions, local-command caveats, image annotations) and
    `<task-notification>` are hidden; `[Request interrupted by user]` stays
    visible but never titles a session. A typed slash command renders as
    `/name args`: it is visible when it drives a model turn (an `isMeta`
    expansion follows) and hidden when it is answered locally
    (`<local-command-stdout>` follows, e.g. `/model`).
-   The **system prompt** a CLI recorded is a hidden record too
    (`models.system_prompt_message`: role `system`, `label` `"system prompt"`,
    rendered `Hidden · system prompt`, `"label"` in JSON output). It is read
    on demand in `get_messages`, never during discovery, and leads the
    transcript even where the CLI wrote it after the first prompt. Sources:
    Claude `api-request-shape` records (`shape.system` blocks; 2.1.301+, main
    thread only, since agent files carry none), Codex
    `session_meta.base_instructions.text` (older: `instructions`; main thread
    only), Copilot `system.message` events, Cline's top-level `system_prompt`,
    and pi's `role: "system"` message (its `sections` joined). A prompt is
    repeated only when its text changes. Tool definitions stored beside it
    (Claude `shape.tools`, pi `toolsAdded`, Codex `additional_tools`) are not
    rendered. Codex `developer` response items are hidden records (role
    `developer`), except the first, which repeats the system prompt. Search
    never matches the system prompt (`search._message_texts` skips it; the
    JSONL paths never extracted it). opencode stores only instruction
    fragments (`instruction_blob`), Gemini and agy nothing; Cursor is
    unchecked.
-   Claude **injected messages** are hidden records as well. Claude Code
    2.1.301+ logs each model call as an `api-request` record (message list =
    first `keep` messages of request `base`, then `tail`, a list of message
    hashes) and writes an `api-request-blob` for any message the transcript
    does not hold in the form it was sent. `providers/claude_requests.py`
    (`RequestLog`) collects the `system`- and `user`-role blobs during the
    same `get_messages` pass; `claude._injected_messages` turns their text
    blocks into hidden records: mid-conversation `role: "system"` messages
    (environment, skill listing, nudges; `Hidden · system`) at the time of the
    request that first sent them, and the `<system-reminder>` blocks sent in
    front of a typed prompt (`Hidden · user`) immediately before that prompt.
    Text the transcript already renders is skipped (compared stripped, and as
    `/name args` for a slash command). A message sent only by requests on a
    rewound branch (every assistant record naming the request via `requestRef`
    is off the active branch) is dropped. Assistant blobs, non-text blocks,
    and tool definitions are not rendered, and sub-agent files carry no
    request records. Whole requests are deliberately **not** rebuilt: a
    rebuilt body (`params` + shape + messages + `cacheControl` markers,
    SHA-256 of key-sorted compact JSON) matched the logged `requestDigest`
    for only 4,098 of 12,884 requests measured on 2026-12-06, the misses
    concentrated in sessions using a custom output style.
-   A session is **empty** (`SessionMeta.is_empty`) when it has no prompt the
    user wrote and no real model turn (Claude's `<synthetic>` replies don't
    count) — e.g. a session where only `/model` was run. Empty sessions are
    titled by their commands (`/model · no conversation`), marked `∅` in the
    tree, reported as `"empty": true` by `sesh sessions`, and removable with
    `sesh clean --empty`.
-   Each content block in a provider response becomes a separate
    `Message` with a `content_type` field: `"text"`, `"tool_use"`,
    `"tool_result"`, or `"thinking"`. Tool and thinking messages are
    hidden by default; the TUI toggles them with `t`/`T`.

## Data locations

| Provider | Path                               | Format     |
| -------- | ---------------------------------- | ---------- |
| Claude   | `~/.claude/projects/{encoded}/`    | JSONL      |
| Codex    | `~/.codex/sessions/YYYY/MM/DD/`    | JSONL, `.jsonl.zst` |
| Cursor   | `~/.cursor/chats/{md5}/*/store.db` | SQLite     |
| Copilot  | `~/.copilot/session-state/{uuid}/` | YAML+JSONL |
| pi       | `~/.pi/agent/sessions/{encoded}/`  | JSONL      |
| Gemini   | `~/.gemini/tmp/{dir}/chats/`       | JSON       |
| opencode | `~/.local/share/opencode/`         | SQLite+JSON |
| Cline    | `~/.cline/data/sessions/`          | JSON+SQLite |
| agy      | `~/.gemini/antigravity-cli/`       | JSONL+SQLite+protobuf |

The pi encoded directory wraps the cwd with leading and trailing `--`
(e.g. `/Users/me/proj` -\> `--Users-me-proj--`). Each session is one
JSONL file named `{ISO-timestamp}_{uuid}.jsonl`; the first line is a
`type:"session"` header carrying the cwd. The provider always recovers
the real cwd from that header, never from the encoded folder name. Pi
rewinds preserve sibling branches through `id` / `parentId`; branch-only
navigation is ephemeral, so the final appended node is Pi's persisted resume
leaf and sesh projects its ancestry before loading messages.

The Gemini CLI `{dir}` component is either SHA-256 of the project cwd or
a friendly name assigned in `~/.gemini/projects.json` (a `{path: name}`
mapping). Each session is one pretty-printed JSON file named
`session-{YYYY-MM-DDTHH-MM}-{shortid}.json` carrying `sessionId`,
`projectHash`, `startTime`, `lastUpdated`, `messages`, and an optional
`summary`. The hash is not invertible, so the provider resolves real
paths through `projects.json` (by name and by hashing each known path);
unresolvable hash dirs fall back to the tmp directory path with a
`gemini:{hash8}` display name. Because the files are single JSON
documents (not JSONL), they are parsed with `json.load` on demand
rather than line-by-line.

opencode has three on-disk formats, all supported by the provider
(sessions found in SQLite take precedence over the same ID in JSON):

-   **SQLite v2** (opencode 2.0+): `opencode.db` / `opencode-{channel}.db`
    with `session_v2` and `session_message` tables. Each `session_message`
    row is a whole message (`type` = `user` / `assistant` / `synthetic` /
    `system` / `skill` / `shell` / `compaction` / `idle` / `*-switched`),
    ordered by `seq`, with assistant content blocks and tool output inline in
    its JSON `data`; there is no `part` table. Child sessions (`parent_id`)
    are excluded from the list and counted on the root's `subagent_count`
    (nested descendants included); `load_subagents` renders them as
    sub-agent threads, and delete removes them with the parent. The 2.0 migration
    copies v1 rows into the v2 tables **without dropping the v1 tables**, so a
    DB can hold both: the v2 copy of a session wins, and delete/move touch
    both copies. `opencode.db` is read before other `opencode*.db` files so a
    stale `opencode-next.db` (an earlier v2 DB location) never wins dedup.
-   **SQLite v1** (2026, pre-2.0): the same files with `session`,
    `message`, and `part` tables. `message.data` / `part.data` are JSON
    columns holding the V1 message/part payloads. `session.parent_id` marks
    `task`-tool sub-agent sessions, handled as in v2 (verified against
    opencode 1.19.3); a schema without that column has no sub-agents.
-   **Legacy JSON storage** (2025-era):
    `storage/session/{projectID}/{sessionID}.json` (session info),
    `storage/message/{sessionID}/{messageID}.json` (message info), and
    `storage/part/{messageID}/{partID}.json` (content parts; the older
    nested `storage/part/{sessionID}/{messageID}/` layout is also
    read).

Cline's data dir resolves as `CLINE_DATA_DIR` (if set and non-empty), else
`${CLINE_DIR}/data`, else `~/.cline/data` — matching the extension's own
precedence. In aggregation mode the env overrides are **not** consulted (they
describe this machine, not the mirrored host); the root is
`{base_dir}/.cline/data`. Only the **`next` (SDK) bundle's** store is read; the
`legacy` bundle's VS Code `globalStorage/saoudrizwan.claude-dev/tasks/` tree is
an explicit non-goal (the formats share nothing, and legacy discards reasoning
traces before they reach disk), so a user on that bundle sees no Cline sessions.
Each session is one directory `sessions/{sessionId}/` (ids are
`{msEpoch}_{suffix}`) holding a `{sessionId}.json` record and a
`{sessionId}.messages.json` transcript, both single JSON documents parsed with
`json.load` on demand. Discovery reads only those files: the sibling
`db/sessions.db` index is redundant with them and has a live writer (VS Code
holds it open in WAL mode), so the DB is touched only by `delete_session` and
`move_project`, which must keep Cline's own index in sync. The recorded
absolute `messages_path` is never trusted — it is recomputed from the scanned
directory, because in aggregation mode it points at the source host. Project
paths come from `workspace_root` (falling back to `cwd`); chat-mode sessions
sit in `{data_dir}/workspaces/chat` and are grouped under a `cline:chat`
pseudo-project (matched on the trailing `data/workspaces/chat` segments, so a
mirrored host's absolute path is recognized too). Session identity is the
directory name, not the record's internal `session_id`, so discovery, search,
and delete all address the same session. Records whose directory name is not
traversal-safe, or that carry a `version` other than `1`, are skipped; a
missing `version` is accepted. Sub-agent records (`is_subagent`) are excluded
from the session list and from search results, and counted onto the parent via
`parent_session_id`; `discover_subagents` / `load_subagents` are deferred until
a real spawned session exists to verify against.

The sessions cache is keyed on the transcript file, so it may only stand in for
the fields the transcript produces (`message_count`, `input_tokens`). Summary,
model, timestamps, and token totals are rebuilt from the record on every scan —
Cline rewrites the record alone when it backfills a generated title, which a
transcript-keyed cache entry would otherwise never pick up.

Antigravity CLI (`agy`, provider id `agy`; verified against 1.5.12) keeps one
conversation per UUID under `~/.gemini/antigravity-cli/`
(`{base_dir}/.gemini/antigravity-cli` in aggregation mode):

-   `brain/{id}/.system_generated/logs/transcript_full.jsonl` — the transcript
    sesh parses, one record per step (`transcript.jsonl` is the same with long
    tool output truncated, and `logs/chunks/` repeats both; only
    `transcript_full.jsonl` is read and searched, falling back to
    `transcript.jsonl` when it is absent).
-   `conversation_summaries.db` — agy's index (`conversation_summaries`:
    `title`, `preview`, `workspace_uris` JSON, `parent_conversation_id`,
    `agent_name`, a protobuf `raw_summary`; plus the FTS5 `conversations_fts`).
    Read with `agy._open_readonly`: `mode=ro` first, then `immutable=1`, because
    a WAL-mode database agy closed cleanly has no `-shm` and a read-only open
    may not create one (`SQLITE_CANTOPEN`).
-   `conversations/{id}.db` — agy's real state: protobuf blobs, including
    `trajectory_metadata_blob.data`, whose field `(1, 1)` and field `7` hold the
    workspace URI. agy **regenerates the index row from this blob**, so the
    index is not the source of truth for the workspace.
-   `jetbox_summaries_proto.pb` (repeated top-level entries: field 1 the id,
    field 2 the summary), `cache/last_conversations.json` (`{path: id}`, what
    `agy -c` continues), `cache/conversation_metadata.json` (stale-prone),
    `presence/{id}.lock`, `annotations/{id}.pbtxt`, `history.jsonl`.

Record types: `USER_INPUT` (the prompt wrapped in `<USER_REQUEST>`, followed by
injected `<ADDITIONAL_METADATA>` / `<USER_SETTINGS_CHANGE>` blocks that become
hidden records; the *last* closing tag delimits the prompt),
`PLANNER_RESPONSE` (`content`, `thinking`, `tool_calls`, per-call `model` and
token counts), `GENERIC` (a tool result with no tool name or call id, paired
with the pending calls in order), and `SYSTEM_MESSAGE` (hidden, except that in
a sub-agent thread the parent's `[Message] … sender={parent} … content=…` is
that thread's prompt and renders as the user turn). Unknown types with content
are kept as hidden records. `input_tokens` excludes cached tokens, so context is
`input_tokens + cache_read_tokens`.

The transcript is append-only. `/rewind` leaves the abandoned records in place
and continues from an earlier `step_index`; `agy.read_transcript` therefore
drops every active record whose index is not below an incoming record's. Token
totals are summed over all records, abandoned ones included.

Workspace URIs are percent-encoded with `/@+,&=;:$` left unescaped
(`agy.path_to_uri`, measured against a directory named with every ASCII
punctuation character); matching always happens on the decoded path. Project
paths come from the index row's first URI, else the conversation's own blob,
else the `agy:unknown` pseudo-project (the `brain` directory). The sessions
cache is keyed on the transcript, so it stands in only for transcript-derived
fields; summary, project path, and sub-agent count are rebuilt from the index
and sidecars on every scan.

The protobuf blobs have no schema available, so `agy.pb_rewrite` edits them
schema-less: it walks the wire format, offers each length-delimited value to a
replacer, recurses into values that parse as messages, and re-encodes only the
fields on the path to a change, leaving every other byte (and any non-canonical
encoding) untouched. The move replacer accepts only a value that is entirely a
`file://` URI under the old path.

The opencode project path comes from the session's `directory` field,
never from project IDs or folder names. A staged `/undo` keeps physical
messages/parts available for `/redo` and stores its logical cutoff in the
session's `revert.messageID` plus optional `revert.partID`; sesh applies that
cutoff to transcripts, discovery metadata, and global search in all formats.
In v2 the cutoff hides the target message and everything after it in `seq`
order (`partID` is ignored, as in opencode's own UI).

opencode's SQLite databases run in WAL mode: recent writes sit in
`opencode.db-wal` and leave the main file's mtime/size unchanged, so DB-backed
sessions are **never** served from the mtime-keyed sessions cache (the
queries are indexed and cheap). A DB with neither schema is reported by
`sesh doctor` (`[schema]` warning, via the optional
`SessionProvider.diagnostic_issues()` hook) rather than reading as "no
sessions found".

App-managed files follow XDG base directories (absolute `XDG_*` env vars
are honored; empty/relative values fall back to defaults):

-   cache files (`sessions.json`, `index.json`, `project_paths.json`)
    and the `views/` HTML view cache (see HTML rendering below):
    `~/.cache/sesh/` or `$XDG_CACHE_HOME/sesh/`
-   config files (`preferences.json`, `bookmarks.json`):
    `~/.config/sesh/` or `$XDG_CONFIG_HOME/sesh/`

Codex can compress rollouts in place (`X.jsonl` becomes `X.jsonl.zst`) once they
have gone 7 days without a change; `codex_store.py` says what triggers it, with
sources. `textio` opens and rewrites
`.zst` paths transparently, so list rollouts with
`codex_store.rollout_files` (each once; the plain file wins when a backup holds
both) or `every_rollout_file` (delete and move), never with a `*.jsonl` glob.
Search asks `rg --search-zip --count` which of them match (this needs the `zstd`
command) and reads those in Python; without `zstd` it reads them all. Do not use
`-m 1` with `--search-zip`: ripgrep 14.1.1 loses matches when it stops early.

## Adding a provider

1.  Create `src/sesh/providers/yourprovider.py`.
2.  Subclass `SessionProvider` and implement `discover_projects`,
    `get_sessions`, `get_messages`.
3.  Import and instantiate it in `discovery.discover_all()`.

## Session resume

Pressing `o` on a session node suspends sesh and launches the provider's
CLI to resume the session. Pressing `v` opens the selected session in the
stable HTML browser viewer; `L` toggles a private live-updating browser view
(see HTML rendering below). Per-provider commands:

-   **Claude**: `claude --resume <session-id>` (runs in the project
    directory)
-   **Codex**: `codex resume <session-id>`
-   **Cursor**: `agent --resume=<session-id>`
-   **Copilot**: `copilot --resume=<session-id>`
-   **pi**: `pi --session <session-id>`
-   **Gemini**: `gemini --resume <session-id>` (runs in the project
    directory --- Gemini's resume is scoped to the cwd's project).
    Requires a recent Gemini CLI (verified on 0.46; 0.29 only accepted
    a per-project index or `latest`). Sessions whose project path could
    not be resolved (`gemini:{hash8}` fallback) are not resumable ---
    there is no real cwd to run the command in
-   **opencode**: `opencode --session <session-id>`
-   **agy**: `agy --conversation <session-id>` (resumable from any cwd;
    sesh still runs it in the project directory)
-   **Cline**: not resumable — Cline has no resume-by-id CLI, so it is
    absent from `RESUME_COMMANDS` and falls into the ordinary "cannot be
    resumed" path

If the CLI binary isn't on PATH, the status bar shows an error.

## Tool and thinking visibility

Press `t` to toggle tool call/result messages in the message viewer.
Press `T` (shift-t) to toggle thinking/reasoning blocks. Both are hidden
by default. The status bar shows `Tools:ON` / `Think:ON` when active.
Press `h` to toggle hidden records (provider-injected/system text and
local commands); they render dimmed and labelled `Hidden · …` (collapsed
in the HTML viewer) and the status bar shows `Hidden:ON`.
Press `a` to toggle provider-native sub-agent threads (see below); the status bar
shows `Agents:ON` when active. Press `F` (shift-f) to toggle fullscreen
mode for the message pane; the status bar shows `Full:ON` when active.
Press `?` to open the keyboard shortcuts help modal (press `?` or Escape
again to close).

CLI equivalents: `--include-tools`, `--include-thinking`, `--full`
(both) on the `messages` and `export` subcommands; `--include-hidden`
on `messages`/`export`/`view`/`follow` (not implied by `--full`; hidden
records carry `"hidden": true` in JSON output); `--no-agents` on
`view`/`export` suppresses sub-agent sections. These toggles (including
`show_hidden` and `show_agents`), along with the provider filter and sort mode, persist
across launches in `~/.config/sesh/preferences.json` by default (or
`$XDG_CONFIG_HOME/sesh/preferences.json`) (managed by `preferences.py`).

## Transcript reading and navigation

The message pane is `transcript_view.TranscriptView` (a card-per-message
`VerticalScroll`), not a `RichLog`, so nothing is silently truncated.
Identity/composition is provider-neutral and pure in `transcript.py`:

-   **Stable keys** (`transcript.py`). Each message key is
    `{namespace}-{digest}-{occurrence}` — a short SHA-1 over role, content
    type, tool name, timestamp, system flag, and full content, plus a
    per-digest occurrence counter; the visible-list index is never part of
    identity. Keys are stable across appends, tool/thinking/agent toggles,
    chronological sub-agent insertion, and duplicate content. Sub-agent
    interior keys are namespaced by `agent_id`; a sub-agent container's own
    anchor is `agent_anchor(agent_id)` = `agent-{id}`. `compose_transcript`
    splices sub-agent containers in at their spawn timestamp.
    `export.session_html_payload` reuses these exact keys, so TUI and HTML
    share one identity model. Keys are internal viewer ids, not a public
    schema.
-   **Preview / expansion** (`transcript_view.py`). A body longer than
    `PREVIEW_CHARS` (1600) renders a bounded preview plus an omission marker
    (`omission_marker`, e.g. `… 4,280 more characters`). `Enter` on the
    selected card expands it to the complete body (or expands a sub-agent
    container); `Enter` again collapses. The full body always lives in the
    model — only the preview renders until expansion — so a huge transcript
    never renders every full body eagerly. `C` copies the **complete** body
    (`copy_active`), never the preview. Expansion state and the selection
    cursor are keyed by stable key, so they survive `t`/`T`/`a` toggles and
    live rerenders.
-   **Cursor / focus.** The `TranscriptView` container is the single focus
    target (cards are not tab stops); `Tab`/`Shift+Tab` move focus
    tree↔transcript. Within it, `↑`/`↓` (or `j`/`k`), `Home`, and `End`
    move the selection cursor.
-   **Transcript find** (`TranscriptFinder` + `compute_matches`, pure).
    `n` opens/advances find, `N` steps back; in the find input, `Enter`/`↓`
    = next and `Up`/`Shift+Enter` = previous; all wrap around. A `3 / 17`
    counter shows position; the active match is painted distinctly from
    other highlights and scrolled into view. Matching runs over complete
    bodies (tool, thinking, sub-agent included), so a hit past a card's
    preview boundary or inside a collapsed sub-agent is revealed
    (`reveal_match`) rather than hidden. `Esc` closes find and restores
    transcript focus without touching the unrelated session-tree search.
    The active match is preserved by stable key across toggles and live
    appends, and resets gracefully when its card disappears.

### Session details header

`app.format_session_header` (pure) composes the line shown in the
`#message-header` `Static` above the transcript: provider, model, host
(aggregation), full session id, start/end + duration
(`export.format_time_range`), visible message count, sub-agent count,
context/cumulative token totals (`export.token_summary_parts`), and the
resume command when `resume.is_resumable` and the CLI is on PATH. Empty
fields are omitted. The HTML viewer's `export.format_meta_header_html`
mirrors the same fields (with a **Copy ID** button reusing the viewer's
clipboard helper); `export.format_duration` and the two `export`
token/time helpers are shared so both readers agree. `app._format_duration`
is an alias of `export.format_duration`.

## Native sub-agent transcripts

Sesh uses the provider-neutral `SubagentMeta` + `load_subagents(session)` API to
render child-agent threads in the TUI and exports. Claude, Codex, opencode
(SQLite databases only, not legacy JSON storage), and agy currently implement
this API.

### Rewind and rollback history

Provider files can retain abandoned conversation records. Sesh reconstructs the
active logical transcript before normalizing messages: Pi follows `id` /
`parentId` from the final appended node, Claude follows `uuid` / `parentUuid`
from `last-prompt.leafUuid` (or the final main-chain node appended after that
checkpoint, with conservative legacy fallback), Codex replays
`thread_rolled_back.num_turns` over `task_started` / `task_complete` turns, and
opencode projects the message/part cutoff in a staged session `revert`. Two
Claude records are live despite sitting off the single leaf chain
and are handled explicitly: a compaction boundary (`parentUuid: null`) is
bridged via its `logicalParentUuid` so pre-compaction history is retained, and
parallel tool calls are re-admitted in two steps. First, off-chain records
sharing `message.id` with an active record (the same model response) are
admitted: parallel `tool_use` blocks are written as a linear run of records,
but the next turn hangs off whichever result was written last, so out-of-order
results strand the tail of the run. Then sibling `tool_result` records
answering an active `tool_use` are admitted. A rewound response has a new
`message.id`, so abandoned branches stay dropped. Codex turn replay treats a `task_started` arriving
mid-turn as closing the open turn (aborted/nested turns keep their dialogue),
and only records the transcript actually renders count as turn dialogue.
Only Claude records whose `type` is `user` / `assistant` (or absent) are
transcript (`claude._transcript_message`): Claude Code 2.1.300+ also writes
`api-request` / `api-request-shape` / `api-request-blob` records, and a blob's
raw request `message` (no uuid or timestamp) would otherwise render as a
ghost message and disable lineage projection as an "unlinked" record.
During Claude discovery, lineage and branch-sensitive metadata are collected
inline in `_parse_sessions`' single directory scan (never re-read per
session). Active history drives transcript message counts, summaries, and
final context usage; cumulative token/output totals continue to include
abandoned API work because that work was actually incurred. The metadata cache
version must be bumped whenever these reconstruction semantics change (both
the per-file and the per-directory cache entries Claude uses are gated on it).

### Claude per-file scans

Claude operations cost what the session costs, not what its project directory
holds (one directory can reach hundreds of files and close to a gigabyte):

-   **Reading** (`get_messages`, and so `messages`/`export`/`view`/the TUI):
    `claude._session_files` reads `{sessionId}.jsonl` alone when that file
    exists, and scans the directory only for a session with no file of its own.
    Records of that session sitting in *other* files are therefore not read;
    Claude Code does not write such records.
-   **Discovery** has two cache levels in `sessions.json`. The directory entry
    (`dir:{path}`, fingerprint of every top-level file) is the unchanged-directory
    fast path. On a miss, `_parse_sessions_per_file` merges per-file scans
    (`scan:{file}`, keyed on mtime/size, built by `_scan_file`) and re-reads only
    the files that changed. A scan holds the file's session ids, each session's
    finished metadata, what `_redundant_copies` needs (root uuid, `forkedFrom`,
    latest timestamp, and record uuids only for sessions that share a root),
    and the file's share of the project-path vote. Project path, source path,
    host, and `subagent_count` are stamped at merge time, never taken from the
    scan.
-   **Fallback to the whole-directory parse** (`_parse_sessions`) happens when
    files are not independent: a file holds session-less `summary` records
    (applied to other files by `leafUuid`), or a session id appears in more
    than one file. The merge is equivalent to the whole parse otherwise, and
    the tests in `test_provider_claude_per_file.py` compare the two.
-   **Project path**: when a directory's mtime changes (a file added or
    removed), `discover_projects` recounts the `cwd` vote from the same
    per-file scans (`_project_path_from_scans`) when the provider was built
    with a cache, instead of re-reading every file (`_extract_project_path`).

A change to what `_scan_file` stores, like a change to reconstruction
semantics, needs a `CACHE_VERSION` bump.

### Claude Code branches

`/branch` (and resume-with-fork) copies the conversation into a new file under
a new `sessionId`, preserving every record `uuid` and timestamp and stamping
each copied record with `forkedFrom: {sessionId, messageUuid}`; records
appended afterward lack it, and the original gets no back-reference. A branch
and its original therefore share a root user record, yet both are always
listed: `claude._redundant_copies` never hides a session carrying `forkedFrom`
or one named by it. Among unmarked sessions sharing a root (the presumed
legacy resume-copy case, never observed alongside `forkedFrom`), a session is
hidden only when its uuid set is contained in another's (identical sets keep
the newer), so a session with content of its own is never dropped.
`SessionMeta.forked_from` / `forked_at` (parent id, last copied record's
timestamp) feed the `⎇` tree badge, the TUI/HTML "branched from" header note
(`export.format_branch_origin`; the TUI names the parent by title or as
deleted), and `sesh sessions` JSON. A branch's `output_tokens` and
`cumulative_input_tokens` count only its own records, since copied turns were
paid for in the original; `input_tokens` and `message_count` describe the whole
branch. Sub-agents spawned before the branch stay under the original's sidecar
dir and are not shown in the branch. Deleting an original leaves its branches
whole.

Claude titles resolve as the latest `custom-title` (`/rename`, `/branch`), then
a `summary` record, then the latest `ai-title` (Claude Code's generated title),
then the last user-written prompt.

### Codex native subagents

Current Codex releases persist each native subagent as a normal rollout JSONL.
The child `session_meta` has `thread_source: "subagent"`, a root `session_id`,
a direct `parent_thread_id`, and agent path/nickname data under
`source.subagent.thread_spawn`. The Codex provider excludes these child files
from the ordinary session list, counts them on the root session, and loads them
lazily when agents are visible. Because Codex physically forks parent context
into each child rollout, sesh starts the displayed child transcript after its
plaintext `NEW_TASK` handoff. Nested descendants are attached to the root via
`session_id` and displayed as a flat chronological collection in v1. Search
reads the matched Codex file's first-line header so child hits carry the root
session id plus child `agent_id`; current `custom_tool_call` /
`custom_tool_call_output` records render under the normal tool toggle.

### opencode subagents

opencode runs each sub-agent in a child session row whose `parent_id` is the
spawning session: a `session_v2` row for 2.0's `subagent` tool, a `session`
row for 1.x's `task` tool. Child sessions are never listed; the root's
`subagent_count` covers all transitive descendants, delete removes them with
the root, and search drops their hits (in both schemas). `load_subagents` reads
the descendants from the table that holds the root (v2 first, as in
`get_messages`; cycle-safe), converts them with that schema's normal message
mapping (staged-undo cutoff included), and returns one flat list sorted by
`time_created`, the spawn timestamp used for splicing. `description` is the
child's title with 1.x's ` (@{agent} subagent)` suffix stripped (it then equals
the tool call's `description`); `agent_type` is the `agent` field of the
child's first assistant message (the `agent` column is not read); and
`output_tokens` is the child row's `tokens_output`. The parent's tool result
still carries the child's final reply (`<subagent sessionID=…>` in 2.0,
`<task id=…>` in 1.x); the child thread adds the prompt, reasoning, and the
child's own tool calls. Legacy JSON child sessions are not linked to their
parent, so they still list as ordinary sessions.

### agy subagents

An agy sub-agent is an ordinary conversation with its own `brain/{id}/`
transcript and `conversations/{id}.db`. Two records link it to its parent: the
index row's `parent_conversation_id`, and a sidecar the parent keeps at
`brain/{parent}/.system_generated/subagents/{child}.json` (`subagentDescriptor`
`typeName` / `role`, `spawnStepIndex`). The provider unions both, so links
survive a missing or unreadable index. Children are never listed; the root's
`subagent_count` covers transitive descendants, `load_subagents` returns them
as one flat list ordered by first activity (`agent_type` = `typeName`,
`description` = `role`), delete removes them with the root, and
`AgyProvider.locate` maps a search hit in a child transcript to the root
session with the child as `agent_id` (and the root transcript as
`root_file_path`, so `sesh clean` deletes the root).

### Claude Code subagents

Claude Code writes each sub-agent (Task/Agent tool) run to a separate
`agent-{id}.jsonl` file. Only the Claude provider handles these.

-   **Discovery API** (`providers/claude.py`): `discover_subagents(session)`
    returns `SubagentMeta` list across four on-disk layouts — current
    per-session `{project}/{sessionId}/subagents/agent-*.jsonl` (with an
    optional `agent-{id}.meta.json` sidecar for type/fork/description/
    toolUseId), Workflow-tool agents one level deeper
    `{project}/{sessionId}/subagents/workflows/{workflowId}/agent-*.jsonl`
    (same sidecar; the `SubagentMeta.workflow_id` field is set, labels carry a
    shortened `[wf_…]` marker), legacy `{project}/subagents/agent-*.jsonl`, and
    oldest `{project}/agent-*.jsonl` (the last two attribute a file to a session
    by the internal parent `sessionId`, probed cheaply from the file head —
    a non-matching legacy file is skipped without a full read). Workflow agents
    exist only under the current per-session layout (no legacy variants); they
    are ordered after the top-level agents, grouped by workflow id, and each
    workflow dir name is gated on the same traversal-safe allowlist as the
    session/agent ids. Agent-file parsing is defensive (non-dict lines / string
    `message` / non-dict `usage` are skipped) and never filters by `sessionId`
    (an agent file is a single-thread transcript, so forks with no internal
    `sessionId` still load). All id-derived filesystem paths are gated on a
    traversal-safe id. `count_subagents` is a cheap directory glob (current
    layout only — top-level plus `workflows/*/agent-*.jsonl`, no file reads)
    used to populate `SessionMeta.subagent_count` during `_parse_sessions` —
    discovery stays lazy, so no agent files are read during index refresh.
-   **Rendering**: sub-agents are turns, not tool calls. `format_session_html`
    / `format_session_markdown` splice each thread in at its spawn timestamp
    (both via `transcript.compose_transcript`; Markdown cannot collapse, so it
    closes each section with an `*End of sub-agent: …*` line); the TUI
    message pane does the same via the
    pure `app.splice_subagent_threads` helper (anchor before the first
    visible main-thread message with a later timestamp, else trailing).
    Loading is single-pass and lazy: the provider's
    `load_subagents(session)` reads each agent file once, building meta +
    messages together (`discover_subagents` shares that parse for the
    meta-only path). The TUI renders the main thread immediately on select
    and defers ALL agent-file I/O until the `a` toggle first reveals them
    (`_load_subagents` runs in a worker, then re-renders); a large session
    never blocks on agent parsing while agents are hidden. The collapsed
    block shows regardless of tool/thinking toggles; those toggles govern
    the interior. Tree labels get a `⑂N` badge.
-   **Search attribution**: `SearchResult.agent_id` is set for hits inside
    an `agent-*.jsonl` (including the deeper `subagents/workflows/{wf}/`
    layout, whose parent session is recovered from the directory tree); the
    hit is attributed to the parent session, marked
    `⑂` in TUI search rows, and carried in `sesh search` JSON. `sesh sessions`
    JSON carries `subagent_count`. Opening a `⑂` search hit while sub-agents
    are hidden sets a session-scoped auto-show override (`_agents_override`,
    not persisted; status bar `Agents:AUTO`) so the matched interior renders;
    the override clears when another session is selected.
-   **Delete/move hygiene**: `delete_session` removes the per-session sidecar
    dir (which contains `subagents/`, including `subagents/workflows/`) plus
    legacy agent files matching the session's parent id; `move_project`
    rewrites `cwd` inside agent files across all layouts, including the deeper
    `subagents/workflows/{wf}/agent-*.jsonl`.
-   **Cache caveat**: the sessions-cache directory fingerprint only globs
    top-level `*.jsonl`, so agent files added under `{sessionId}/subagents/`
    without touching a top-level file would not invalidate the cached
    `subagent_count`. In normal operation the parent transcript is appended
    when a sub-agent spawns, so the badge refreshes. Folding sub-agent output
    tokens into `sesh stats` is deferred (it would require reading agent files
    during discovery, breaking the lazy-discovery constraint).

## Token usage

Session tree labels show a compact token count (e.g., `18K tok`,
`1.7M tok`) when available. Token data is extracted during session
discovery and cached alongside other metadata. Per-provider sources:

-   **Claude**: last assistant message's `usage` for `input_tokens`
    (context size of the final turn, including cache variants); sums
    `output_tokens` across all turns
-   **Codex**: last `token_count` event ---
    `last_token_usage.input_tokens` for context size;
    `total_token_usage.output_tokens` for cumulative output
-   **Copilot**: `session.shutdown` event's `modelMetrics` (sums
    `inputTokens` + `cacheReadTokens` + `cacheWriteTokens` across all
    models for input; `outputTokens` for output)
-   **pi**: per-assistant-message `usage` blocks. `input_tokens` is the
    LAST turn's `input + cacheRead + cacheWrite`; `output_tokens` sums
    `output` across turns; `cumulative_input_tokens` sums per-turn
    `input + cacheRead + cacheWrite` across the whole session
-   **Gemini**: per-`gemini`-message `tokens` blocks. `input_tokens` is
    the LAST turn's `input` (which already includes cached tokens);
    `output_tokens` sums `output + thoughts` across turns;
    `cumulative_input_tokens` sums per-turn `input` across the session
-   **Cline**: `metadata.usage` on the session record plus the transcript's
    per-message `metrics`. `cumulative_input_tokens` is
    `usage.inputTokens + cacheReadTokens + cacheWriteTokens`; `output_tokens`
    is `usage.outputTokens`; `input_tokens` is the LAST assistant message's
    `metrics.inputTokens + cacheReadTokens + cacheWriteTokens`.
    `metadata.tokensIn` / `tokensOut` are **not** used — they skip tool-call
    turns (verified against a real session)
-   **opencode**: per-assistant-message `tokens` blocks
    (`input`/`output`/`cache.read`/`cache.write`). `input_tokens` is the
    LAST turn's `input + cache.read + cache.write`; `output_tokens` sums
    `output` across turns. In both SQLite formats the session row's
    cumulative `tokens_*` columns provide `output_tokens` and
    `cumulative_input_tokens` directly
-   **agy**: per-`PLANNER_RESPONSE` `input_tokens` / `cache_read_tokens` /
    `output_tokens`. `input_tokens` is the LAST active response's
    `input_tokens + cache_read_tokens`; `output_tokens` and
    `cumulative_input_tokens` sum every response, rewound ones included
-   **Cursor**: no token data available

The `sesh sessions` CLI output includes three token fields:
`input_tokens` (last turn context size), `output_tokens` (total output),
and `cumulative_input_tokens` (sum of all turns' inputs, useful for cost
estimation). Markdown exports include both **Context** and
**Cumulative** token lines in the header when data is present. The TUI
tree label shows only the context-size total.

## Session export

Press `e` in the TUI to export the current session as Markdown to the
system clipboard. The export respects the current tool/thinking
visibility toggles. The formatting logic lives in `export.py` and is
shared by the TUI and the `sesh export` CLI subcommand.

On the CLI, `sesh export` writes to stdout by default; pass
`-o/--output FILE` to write the export to a file (UTF-8; `md`, `json`,
and `html` formats). On success the command prints a small JSON
confirmation (`{"exported": {...}}`) to stdout instead of the transcript.

**Bulk export** (`sesh export --batch`, `_cmd_export_batch`) is the supported
way for other programs to read many sessions: JSON lines in, JSON lines out.
Its line format is an interface. Adding a field is fine; raise `BATCH_FORMAT`
when one changes meaning or goes away. It keeps one provider object per host
for the run, because Codex and agy scan every file before loading sub-agents.
Do not build one per session. A provider's message loader that skips something
it cannot read must call `sesh.read_errors.note`, or batch export reports an
unreadable session as an empty one. See `.plans/active/2026-12-27-bulk-export.md`.

## Damaged transcripts

One damaged file must not hide other sessions. Open transcripts with
`sesh.textio`: `open_text` to show or index a file (bad UTF-8 becomes U+FFFD),
and `open_exact` with `replace_file` to rewrite one, which keeps every byte.
Never write back what `open_text` returned. A JSONL line may be valid JSON but
not an object, so check with `isinstance(entry, dict)`. A rewrite of a record
must serialize it with `dump_line`, not `json.dumps`.

A function that indexes one file is wrapped in `skips_damaged_file`, so anything
unexpected costs that file and prints a warning. Claude files are indexed a
project at a time, and there it costs the project. What gets past both loses the
rest of the provider, and `_run_discovery` prints that too. The TUI does not show
these warnings; `sesh refresh` does.

## HTML rendering (`export --format html` + `view`)

`sesh export --format html` and the `sesh view <id>` convenience
subcommand render a session as a **self-contained HTML page** with
Markdown, syntax highlighting, and **LaTeX** math (`$…$`, `$$…$$`,
`\(…\)`, `\[…\]`). `format_session_html(session, messages)` in
`export.py` emits the whole document; `cmd_view` writes it to a **stable
per-session path** (`viewcache.write_view`), prints the path, and opens it
in the browser (`new=0`) unless `--no-open`. Both honor `--include-tools`
/ `--include-thinking` / `--full`. `cmd_view` discovers fresh via
`_refresh_index` (like `delete`/`clean`) rather than `_require_index`, so
a just-created session — including `last` — is viewable without a manual
`sesh refresh`; discovery is incremental via the on-disk cache so an
unchanged tree costs only stats.

The page has a details header (`format_meta_header_html`) and a **sticky
reader toolbar** (`_toolbar_html`). Every message and sub-agent block
carries a DOM `id` = its stable transcript key (see "Transcript reading
and navigation"), so each has an `#anchor`: fragment highlight + reveal on
load/`hashchange`, and open-`<details>` restoration keyed by identity. (A
live poll re-marks the anchored card via `reapplyAnchor` but never
re-opens its `<details>` or scrolls — only a real navigation reveals.)
There are no per-card copy/link buttons; full-body copy is covered by the
TUI's `C` and `sesh export`.
The toolbar's **transcript find** (input + `i / n` counter + prev/next,
`/` focuses, `Enter`/`Shift+Enter` navigate) and message count render in
**both** static and live documents and work from `file://` with no
server; live-only controls are emitted only for live views, so a static
export can never expose the private polling server.

### TUI browser and live views

The TUI's `v` action reloads the selected session through its provider, applies
the current tools/thinking/agents toggles, writes through `viewcache.write_view`,
and opens the stable `file://` URL. `L` starts/stops `liveview.LiveViewServer`
for the selected session. The server binds only to `127.0.0.1` on an ephemeral
port and uses an unguessable path token; it has no permissive CORS, sends
`no-store`/security headers, and stops when the TUI exits. The browser polls its
same-origin JSON endpoint (default 1.5 seconds). Each request reloads via the
normal provider `get_messages` API, so live main-thread updates work for all
providers; provider-native sub-agents are reloaded when agent display is enabled. A
failed loader refresh retains the last good payload and the page shows a
retrying/disconnected status. The live toolbar adds a status indicator (live /
paused / retrying / disconnected), the last-update time, a browser-side
**Pause/Resume** (does not stop the server — `L` still owns server lifecycle),
a **Follow** toggle (independent of pause), a manual **Refresh**, and an
`N new ↓` badge when follow is off. A single self-rescheduling timer means polls
never overlap. Rerenders are reconciled by stable key: when the old top-level
keys are a strict prefix of the new ones it appends only the new nodes,
otherwise it does a full rerender preserving open `<details>` by key. Scroll
position is preserved and the page auto-follows to the bottom only when Follow is
on and the reader is already near the bottom. In aggregation mode, live view
follows changes in the mirror rather than connecting to the source host.

### View cache (`viewcache.py`)

The HTML is written to a deterministic path
(`$XDG_CACHE_HOME/sesh/views/{session-id}.html`, default
`~/.cache/sesh/views/`) rather than a random `mkstemp` temp file, so
re-running `sesh view` on the same session reuses the same `file://` URL
and `webbrowser.open(url, new=0)` **refreshes the existing browser tab**
instead of opening a new one. The id is sanitized to a traversal-safe
filename stem (with a hash suffix when sanitizing alters the id or it is
over-long, so distinct ids never collide onto one file).

These files are **pure cache** — always regenerable from the session — so
they can be deleted at any time. The original `mkstemp` security
properties are preserved by *relocating, not randomizing*: the file is
written `0600` via a private `mkstemp` temp file in the views dir (created
`0700` when sesh first makes it) that is then atomically `os.replace`-d
onto the stable path. The atomic rename also makes concurrent same-session
views safe (no truncate/interleave) and means a symlink pre-planted at the
stable path is *replaced*, never written through. Cleanup is opportunistic
and needs no background process:

-   `sweep_view_cache()` runs on every `cmd_view` and deletes any `*.html`
    that is older than `MAX_AGE_DAYS` (7) **or** beyond the `KEEP_NEWEST`
    (50) most-recently-modified files (a file survives only if it is both
    fresh and recent). The two triggers are independent on purpose: age
    ages out view-once sessions, and the count cap *also* bounds the burst
    case (scripting `sesh view` over many sessions leaves many *fresh*
    files no age threshold would touch). Re-viewing rewrites a file (fresh
    mtime), so active sessions survive. `now` is injectable for tests.
-   `remove_view(id)` drops a session's view file when the session itself
    is deleted (wired into `cmd_delete`, `cmd_clean`, and the TUI
    `_delete_session`), so a stale view of a deleted session can't linger.

The renderer (KaTeX, markdown-it + markdown-it-texmath, highlight.js) is
**vendored** under `src/sesh/viewer_assets/` (so it ships in the wheel —
top-level `assets/` is not packaged) and **inlined** into the output, so
the file works offline from `file://` with no network. KaTeX's woff2
fonts are base64-inlined into `katex.min.css` for the same reason (which
is why that file is ~360 KB vs. ~23 KB upstream). Assets are substituted
into the template in a single `re.sub` pass (not chained `str.replace`)
because a vendored file can itself contain a placeholder token like
`__DATA__`; the embedded message JSON escapes `</` so it cannot terminate
the data `<script>` early. All vendored libs are MIT/BSD-3 licensed;
upstream license texts live in `viewer_assets/LICENSES/` and versions/
sources are tracked in `viewer_assets/README.md`.

## Bookmarks

Pressing `b` on a session node toggles a bookmark. Bookmarked sessions
show a star in the tree and appear in a dedicated Bookmarks section at
the top. Bookmarks persist across sessions in
`~/.config/sesh/bookmarks.json` by default (or
`$XDG_CONFIG_HOME/sesh/bookmarks.json`).

CLI equivalents:

-   `sesh bookmarks` --- list bookmarked sessions as JSON, joined
    against the index for metadata; bookmarks whose sessions are no
    longer in the index are still listed with `"in_index": false`
-   `sesh sessions --bookmarked` --- filter the sessions list to
    bookmarked sessions only

Bookmarks are local-mode state, so both are disabled in aggregation
mode (like the TUI's `b` binding).

## Session deletion

Pressing `d` on a session node shows a confirmation dialog. On confirm,
the session is deleted via the provider's `delete_session` method:

-   **Claude**: removes matching `sessionId` lines from JSONL files, and
    unlinks a file left holding no other session's records (records
    without a `sessionId`, i.e. `file-history-snapshot`, do not keep a
    file alive: they would survive as a transcript-less stub). Every
    top-level file in the project directory is a candidate, but other
    sessions' files are skipped unread: a file whose cached per-file scan is
    current lists the session ids it holds, and a file with no current scan
    gets a raw byte search for the id before any JSON parsing (see "Claude
    per-file scans")
-   **Codex**: deletes the session JSONL file (and native child rollouts),
    their copies in Codex's databases, and the root's and children's title
    entries in `~/.codex/session_index.jsonl` (always, not behind
    `--history`). `codex_store.delete_session_data` handles the databases
    (`*_N.sqlite` in `~/.codex`, `CODEX_SQLITE_HOME`, or the config's
    `sqlite_home`). The schema is Codex's own, so for the current ones it runs
    `codex delete --force <id>` for each id they hold, children first,
    stopping at the first failure, and re-reads them to verify. It edits only
    what that command leaves (checked against 0.180.0): `turn_metadata_*` and
    older generations. **`codex delete` unlinks the rollout before it clears
    the databases**, so the rollouts are first hard-linked into
    `~/.codex/sesh-delete-{pid}-*/` and put back if anything fails; the next
    discovery (`recover_rollouts`, before files are listed) recovers a folder
    left by a killed process; if it cannot, discovery warns on stderr and
    lists the rest, while a delete stops. A session continued in a second file
    (`rollout-{time}-{id}_{segment}.jsonl`) loses all its files, and its
    segment ids are cleared and checked too. A session (or
    child) a running Codex has loaded (flock on `thread-writer-locks/{id}.lock`)
    is refused before anything is touched, with `CodexSessionLoaded`. **Loaded
    is not the same as open**: the TUI is a client of a shared `codex
    app-server`, which unloads a thread only after it has had no client and
    been idle for 60 s (`thread_unload_delay_secs`; seen in 0.180.0), and the
    lock does not say whether a client is attached. So the CLI
    (`cli._patient_delete`) waits up to 75 s, shared by all deletes of one
    command, then refuses. Ctrl-C during the wait stops there, and `clean`
    still reports what it had deleted (`"cancelled": true`). The TUI does not wait, because it deletes on the UI
    thread; its message says to try again in a minute. Without databases (older Codex) no
    process is started. SQLite does not zero freed pages, so deleted text can
    remain in a database file's free space, as after Codex's own delete
-   **Cursor**: removes the session directory (parent of `store.db`)
-   **Copilot**: removes the session directory
-   **pi**: deletes the session JSONL file
-   **Gemini**: deletes the session JSON file
-   **opencode**: deletes the session/message/part rows from the
    SQLite DB, or the session JSON plus its message/part files in the
    legacy storage tree
-   **Cline**: removes `sessions/{id}/` **and the directories of any
    `is_subagent` children**, then deletes the matching row plus any
    `parent_session_id` rows from `db/sessions.db` (opened read-write with
    `timeout=5`). Files are removed first and a failed removal propagates, so
    a partial delete never edits the index. A missing DB is fine; an
    unopenable or locked one raises after the files are gone rather than
    failing silently

-   **agy**: mirrors agy's own delete (F4 in `/resume`, verified by diffing the
    store around a real delete) for the conversation and its sub-agents:
    `brain/{id}/`, `conversations/{id}.db` (+ `-wal`/`-shm`), the
    `conversation_summaries` row and its `conversations_fts` rows, and the
    entry in `jetbox_summaries_proto.pb`. It additionally clears what agy
    leaves behind (`presence/{id}.lock`, `annotations/{id}.pbtxt`, and the
    conversation's entries in both `cache/` files). `brain` directories are
    removed first and a failure propagates, so a partial delete never edits
    the index; an unopenable index raises after the files are gone. SQLite
    does not zero freed pages, so deleted text can remain in the index file's
    free space, exactly as after agy's own delete

CLI equivalents:

-   `sesh delete <session-id>` --- delete a session by ID, and its whole
    panel if it is in one (see "Panels"; `--session-only` and `--provider`
    opt out)
-   `sesh delete last` --- delete the most recently active session (the
    one with the newest `timestamp` in the index); scope it to one
    provider with `--provider`
-   `sesh clean <query>` --- delete all sessions matching a search query
-   `sesh clean --empty` --- delete every empty session (see Key
    conventions); discovers fresh first. Neither form looks at panels

Both commands require interactive confirmation by default. In
non-interactive contexts (piped stdin, LLM agents), they refuse unless
`--force` is passed. Use `--dry-run` to preview without deleting.

### Prompt history (`--history`, off by default)

`sesh delete --history` / `sesh clean --history` (and the TUI dialog's "Also
delete prompt history" checkbox, which always starts unchecked and is not a
saved preference) also remove the session's entries from the provider CLI's
prompt history, via the optional `SessionProvider.delete_history(session,
dry_run)` hook returning a `prompt_history.HistoryReport`:

-   **Claude**: `~/.claude/history.jsonl` lines whose `sessionId` matches.
    Legacy entries with no `sessionId` are kept (they cannot be attributed).
    Long pastes live in `~/.claude/paste-cache/{contentHash}.txt`; a paste
    file is deleted once no surviving history entry references its hash.
-   **Codex**: `~/.codex/history.jsonl` lines whose `session_id` is the root id.
-   **Gemini**: entries in the project's `~/.gemini/tmp/{dir}/logs.json`
    (sibling of the session's `chats/` dir) whose `sessionId` matches.
-   **agy**: `~/.gemini/antigravity-cli/history.jsonl` lines whose
    `conversationId` is the root id. The prompt that *starts* a conversation
    is written before the id exists, and `agy -p` prompts are not recorded at
    all, so those entries cannot be attributed and are kept.
-   **Copilot / opencode**: unsupported (`"supported": false`). Their prompt
    histories (`command-history-state.json`, `prompt-history.jsonl`) carry
    no session id, and matching on prompt text would be a guess. pi and
    Cline keep no prompt history; Cursor is unverified.

Without `--history`, an interactive run (TTY stdin, no `--force`) asks a
second `[y/N]` question right after the delete confirmation and before
anything is deleted, e.g. `Also delete 3 prompt-history entries from
~/.claude/history.jsonl? [y/N]` (`cli._prompt_for_history`; `clean` asks once
with totals across all targets). It is skipped when a dry-run preview finds
nothing to remove or the provider is unsupported; the default is no, and
Ctrl-C aborts the whole command. `--force` and non-interactive runs never
ask, so scripts get history removal only with an explicit `--history`.

History is touched only after `delete_session` succeeds. JSON output gains
`history: {supported, removed: {path: n}, files_removed}` (per session for
`clean`), or `history_error`; a history error exits non-zero even though the
session itself was deleted. These files are appended by every live
`claude`/`codex` process, so `prompt_history._rewrite_guarded` streams the
filtered copy to a same-directory temp file (original mode preserved),
re-stats the original before `os.replace`, and starts over if it changed
(`ATTEMPTS` tries, then `HistoryWriteError`). That narrows the race with
concurrent appenders but cannot close it; the CLIs take no shared lock.

## Panels

sesh-panel, a separate optional tool, runs one discussion through several
agents and records which native sessions belong to it. `src/sesh/panels.py`
reads those membership files; nothing else in sesh depends on them, and with
none present the output is unchanged.

-   **Files**: `~/.local/share/sesh-panel/groups/{panel id}.json` (or
    `$SESH_PANEL_HOME/groups/`), with `version` 1, `id`, `lead` and `members`
    (provider name to session id). In aggregation mode each host's default
    folder and `.pi/agent/sesh-panel-groups/` are read, and panels group
    within a host. Invalid files are skipped.
-   **Grouping is presentation only.** `collapse` (`sesh sessions`,
    `sesh search`; `--ungrouped` opts out) and `tree_rows` (the TUI; `g`
    toggles) show one row per panel. The index, stats, bookmarks, exports and
    ID lookup keep native records. The TUI does not group while filtering.
-   **Whole-panel delete** (`delete_panel`; `sesh delete` on any member, `d`
    on a grouped row) is local only. It takes sesh-panel's own lock
    (`locks/{id}.state`), then refuses if the manifest, conversation or
    mirror copy (`group_mirror` in sesh-panel's config) disagree or a round's
    process is alive. Paths are built from the validated panel id, never read
    from a manifest. The **Codex member goes first**, because it is the one
    that can refuse (see "Session deletion"). A failure there leaves the panel
    whole; a later one leaves earlier deletions in effect, and the panel can
    be deleted again through a remaining member. Files that cannot be removed
    once the sessions are gone are named in the error.
-   `sesh clean` deletes matching sessions only. It neither removes the panel
    nor checks whether it is running.

## Project move

Press `m` on a project or session node to move a project path. The move
dialog supports:

-   **Full Move**: move files on disk and rewrite provider metadata
-   **Metadata Only**: rewrite provider metadata only (for already-moved
    files)

CLI equivalent:

-   `sesh move <old-path> <new-path>`
-   `sesh move <old-path> <new-path> --metadata-only`
-   `sesh move <old-path> <new-path> --dry-run`

Cline's `move_project` rewrites `workspace_root` and `cwd` (prefix match) in
each `{sessionId}.json` **and** in the matching `db/sessions.db` rows, which
are the index Cline itself reads. Both passes match with the same
case-sensitive Python helper and rewrite each row once: a SQL `LIKE` prefix
pass would be case-insensitive for ASCII and could rewrite index rows the JSON
pass correctly skipped. The old path also appears inside
`system_prompt` and inside tool output; those are left alone, as the Claude
provider already tolerates embedded stale paths.

agy's `move_project` rewrites only the conversation's *workspace*, in every
place agy keeps it: `trajectory_metadata_blob` in each `conversations/{id}.db`,
the index row (`workspace_uris` and `raw_summary`), `jetbox_summaries_proto.pb`,
sub-agent sidecars (`workspaceUris`), `cache/last_conversations.json` (re-keyed;
an entry already present for the new path wins), `cache/conversation_metadata.json`,
and the `workspace` of `history.jsonl` entries (through the guarded rewrite).
Rewriting the index alone does not survive: agy rebuilds the row from the blob
on the next resume (verified both ways with real conversations). Paths in
recorded tool calls, tool output, and system prompts are left alone, and
`settings.json`'s `trustedWorkspaces` is deliberately not edited, so agy asks
once whether to trust the new location. Index rows are matched in Python on the
decoded path, never with SQL `LIKE`. `sesh move --dry-run` counts conversations
via `AgyProvider.move_candidates`.

Gemini sessions are not covered by project move: the format stores the
cwd only as a SHA-256 `projectHash` inside every session file, so a move
would require rewriting whole JSON documents plus `projects.json`.

## CLI subcommands (JSON output)

All subcommands output JSON to stdout. Run `sesh refresh` first to build
the index, then query it.

| Command                                                                                                   | Description                              |
| --------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| `sesh`                                                                                                    | Launch the TUI (default, no subcommand)  |
| `sesh refresh`                                                                                            | Discover sessions and rebuild the index  |
| `sesh doctor [--provider NAME] [--strict] [--human]`                                                       | Read-only provider and dependency diagnostics (JSON or human-friendly text) |
| `sesh projects`                                                                                           | List projects from the index             |
| `sesh sessions [--project PATH] [--provider NAME] [--since DATE] [--until DATE] [--limit N] [--bookmarked] [--ungrouped]` | List sessions with optional filters      |
| `sesh stats [--project PATH] [--provider NAME]`                                                           | Aggregate session statistics from the index |
| `sesh messages <id\|last> [--limit N] [--offset N] [--summary] [--include-tools] [--include-thinking] [--full] [--include-hidden]` | Load messages for a session              |
| `sesh search <query> [--titles-only] [--provider NAME] [--project PATH] [--since DATE] [--until DATE] [--limit N] [--ungrouped]` | Search session titles and transcript text, ranked |
| `sesh bookmarks`                                                                                          | List bookmarked sessions (joined with the index) |
| `sesh delete <id\|last> [--provider NAME] [--session-only] [--history] [--force] [--dry-run]`             | Delete a session (and its panel) by ID, or the most recent with `last` |
| `sesh clean <query>\|--empty [--history] [--force] [--dry-run]`                                           | Delete sessions matching a search query, or all empty sessions |
| `sesh resume <id\|last> [--provider NAME]`                                                                | Resume a session in its provider's CLI   |
| `sesh export <id\|last> [--provider NAME] [--format md/json/html] [-o FILE] [--include-tools] [--include-tool-calls] [--include-thinking] [--full] [--include-hidden] [--no-agents] [--summary]` | Export a session to Markdown, JSON, or HTML |
| `sesh export --batch [content flags]`                                                                     | Export the sessions listed on stdin, one JSON object per line |
| `sesh view <id\|last> [--provider NAME] [--include-tools] [--include-thinking] [--full] [--include-hidden] [--no-agents] [--no-open]` | Render a session as HTML and open it in the browser |
| `sesh follow <id\|last> [--provider NAME] [--include-tools] [--include-thinking] [--full] [--include-hidden] [--no-agents] [--no-open]` | Open a live-updating browser view until Ctrl-C |
| `sesh move <old> <new> [--metadata-only] [--dry-run]`                                                     | Move project path and update metadata    |
| `sesh snapshot save`                                                                                      | Capture Terminal.app tabs (macOS only)   |
| `sesh snapshot list`                                                                                      | List stored snapshots                    |
| `sesh snapshot show <id>`                                                                                 | Print full snapshot JSON                 |
| `sesh snapshot reopen <id> [--all] [--dry-run]`                                                           | Reopen Terminal tabs from a snapshot     |
| `sesh snapshot delete <id> [--force] [--dry-run]`                                                         | Delete a stored snapshot                 |

The index is stored at `~/.cache/sesh/index.json` by default (or
`$XDG_CACHE_HOME/sesh/index.json`).

`messages`, `resume`, `export`, `view`, and `delete` all accept the
literal `last` in place of a session ID, resolving to the most recently active
session (the newest `timestamp` in the index); `--provider` scopes
`last` to one provider. `view`, `messages`, `export`, `delete`, and
`clean` discover fresh via `_refresh_index` before resolving (so a
just-created session — including `last` — needs no manual `sesh
refresh`); discovery is incremental via the on-disk cache. `search` does the
same, for current titles and timestamps. The remaining
read commands (`projects`, `sessions`, `stats`, `bookmarks`) read the
on-disk index via `_require_index` and still require a prior `refresh`. `sesh sessions --since/--until` accept ISO
dates or datetimes (e.g. `2026-06-01`); timezone-naive values are
treated as UTC, and the bounds are inclusive. `--limit N` sorts by
timestamp descending before slicing, so it returns the N newest
sessions.

## Terminal tab snapshots

`Shift+S` in the TUI (or `sesh snapshot save` on the CLI) captures the
state of every open Terminal.app tab --- its window/tab index, working
directory, scrollback tail, and the resume command for any coding-agent
session running in that tab. `sesh snapshot reopen <id>` respawns those
tabs, each one running its resume command in its original CWD. Snapshots
are macOS-only in v1; the gate lives in
`sesh.snapshots.backend.get_backend()` (returns `None` off Darwin).

Layout:

-   `src/sesh/resume.py` -- shared resume-command mapping
    (`RESUME_COMMANDS`, `is_resumable`, `resume_argv`,
    `resume_binary_available`). Used by the CLI, the TUI, and the
    snapshot subsystem. PATH-presence is decoupled from resumability so
    capture can persist `cmd_args` even when the CLI isn't installed at
    snapshot time.
-   `src/sesh/snapshots/core.py` -- backend-agnostic dataclasses and
    JSON I/O (`Snapshot`, `SnapshotTab`, `SnapshotResume`,
    `RestorePlan`, `RestoreReport`), `capture` / `save` / `load` /
    `list_snapshots` / `delete` / `build_restore_plan` / `restore`, and
    resume-info resolution (`_resolve_resume`: the process tiers below,
    then scrollback explicit-line parsing and ripgrep-based search).
-   `src/sesh/snapshots/live.py` -- process-based resume resolution:
    `find_agent` (the tab's agent process), `live_process` (the
    `LiveProcess` handed to `SessionProvider.live_session_id`),
    `descendant_pids`, `list_open_files` (`lsof`), and
    `active_candidates` (the `activity` tier).
-   `src/sesh/snapshots/backend.py` -- `TerminalBackend` Protocol,
    `CapturedTab` / `RestoreOutcome` dataclasses, `TerminalBackendError`,
    and `get_backend()`.
-   `src/sesh/snapshots/terminal_app.py` -- Darwin/Terminal.app backend.
    `_run_osascript`, `_tty_processes` and `_resolve_cwd` (via `ps` +
    `lsof`), and AppleScript snippets for capture and restore.

Backend failures are reported, never saved as an empty snapshot. The
capture script skips a window or tab it cannot read (Terminal can list
windows with no id, name, or tabs; asking for their tabs raises -1728),
so one such window no longer aborts the capture. `_run_osascript` raises
`TerminalBackendError` on a non-zero exit (carrying osascript's stderr),
a timeout, or a missing `osascript`; `capture()` and `restore()` re-raise
it as `SnapshotsBackendError`, which the CLI prints before exiting 1 and
the TUI shows in the status bar.

Resume metadata is resolved at **save time**, not at restore time, and
starts from the tab's processes rather than its scrollback
(`snapshots/live.py`, `core._resolve_resume`). The backend lists every
process on the tab's tty (`CapturedTab.processes`); `live.find_agent` picks
the earliest-started one whose binary is a provider CLI (seeing through a
`node` launcher). `SnapshotResume.source` records which tier answered:

1.  `process` --- the provider's own record of what that process has open,
    through the optional `SessionProvider.live_session_id(LiveProcess)` hook.
    It follows in-app session switches. Implemented where the CLI keeps such
    a record (each verified against a live process):
    -   **Claude**: `~/.claude/sessions/{pid}.json` (`sessionId`; a record
        whose `startedAt` is more than 300 s from the process start is a
        reused pid and is ignored).
    -   **Copilot**: `session-state/{id}/inuse.{pid}.lock`, where the pid is
        the native child of the `node` launcher, so the whole process tree
        (`LiveProcess.pids`) is tried.
    -   **agy**: the `presence/{id}.lock` the process holds open (`lsof`).
        The files are empty and outlive the process, so only an open one
        counts; sub-agent locks map to their root.
    Codex, pi, Gemini, and opencode keep no such record (Codex's
    `thread-writer-locks/{id}.lock` carries no pid, and its holder can be the
    shared `codex app-server` instead of the tab's own process; the opencode
    TUI is a client of a shared `opencode serve` process).
2.  `argv` --- a session id on the agent's command line (`codex resume <id>`,
    `pi --session <id>`, ...). Exact at launch, stale if the session was
    switched in-app afterward. A fork (`--fork-session`, `codex fork`) is
    skipped: it names the session it copied.
3.  `activity` --- the only session of that provider in the tab's cwd whose
    last activity is after the process started (fresh discovery, run only
    when a tab reaches this tier).
4.  `search` --- several such sessions (or none): scrollback phrases are fed
    to `ripgrep_search`, and a hit counts only for that provider, that cwd,
    and, when there are candidates, one of them.

A tab with no agent process (or a backend that lists no processes) falls
back to its scrollback: the LAST explicit resume line
(`_parse_explicit_resume`, source `explicit`), then phrase search over every
resumable provider. When no tier answers, the tab gets **no** resume command
rather than a doubtful one.

`activity` and `search` are guesses (`SnapshotResume.is_guess`): the snapshot
JSON carries `"guess": true`, and the restore plan marks the row
`(guessed session)` in the TUI preview and in `sesh snapshot reopen` output.
Scrollback phrases are cut from the longest run of words free of regex
metacharacters (`_longest_literal_run`), because `ripgrep_search` treats any
query holding one as a regex.

Snapshot files live at `$XDG_DATA_HOME/sesh/snapshots/<id>.json`
(default `~/.local/share/sesh/snapshots/`). Files include
`schema_version` (currently `1`); loads of unsupported versions raise
`SnapshotsSchemaError`.

Tests stub `_run_osascript`, `_resolve_cwd`, and `ripgrep_search`; no
real Terminal.app or `osascript` calls happen in the suite. An autouse
`isolate_live_processes` fixture stubs `_tty_processes` and
`live.list_open_files`, so no test runs real `ps` or `lsof`. The
`fake_backend` and `tmp_snapshots_dir` fixtures in `tests/conftest.py`
let cross-platform tests exercise the core, CLI, and TUI paths.

## Aggregation mode (cross-machine browsing)

`sesh` can browse sessions mirrored from multiple machines through a
read-only **aggregation mode**. The user maintains a single tree
containing per-host subtrees (one mirrored `$HOME` per host):

```
$SESH_AGGREGATION_ROOT/
  laptop/
    .claude/projects/...
    .codex/sessions/...
    .pi/agent/sessions/...
  desktop/
    .claude/projects/...
    ...
```

Sync is owned by the user (rsync / Syncthing / Dropbox / etc.) ---
`sesh` does not push or pull. Typical setup on the aggregator machine:

```bash
rsync -a --delete laptop:.claude/  $SESH_AGGREGATION_ROOT/laptop/.claude/
rsync -a --delete laptop:.codex/   $SESH_AGGREGATION_ROOT/laptop/.codex/
rsync -a --delete laptop:.pi/      $SESH_AGGREGATION_ROOT/laptop/.pi/
rsync -a --delete laptop:.local/share/opencode/  $SESH_AGGREGATION_ROOT/laptop/.local/share/opencode/
rsync -a --delete laptop:.cline/   $SESH_AGGREGATION_ROOT/laptop/.cline/
rsync -a --delete laptop:.gemini/  $SESH_AGGREGATION_ROOT/laptop/.gemini/
```

Activate aggregation mode with either:

-   `SESH_AGGREGATION_ROOT=/path` environment variable (ambient default,
    intended for pi-pulse / launchd / cron).
-   `sesh --aggregation-root /path ...` CLI flag (per-invocation
    override).

Behavior in aggregation mode:

-   Local-mode providers are **not** scanned (no double-counting).
-   Every `Project` and `SessionMeta` carries a `host` field
    (`"laptop"`, `"desktop"`, etc., derived from the subdirectory name).
-   `sesh sessions`, `sesh projects`, `sesh stats`, `sesh messages`,
    `sesh export` all include `host` in their JSON output.
-   The TUI tree shows `[host] project-name`; the status bar shows
    `Agg:{N hosts}`.
-   The on-disk index (`~/.cache/sesh/index.json`) is **not**
    overwritten in aggregation mode --- it stays owned by local-mode
    runs. Aggregation queries always rebuild fresh from the source tree.
-   Identical project paths on different hosts stay separate. The
    internal project key is `"{host}::{project_path}"`; consumers should
    use the `host` field on `Project` rather than parsing the key.

Disabled in aggregation mode (would only affect the aggregator's mirror,
which the next rsync overwrites --- and resume needs the source host's
local CLI state anyway):

-   `o` / `sesh resume` --- would launch the local CLI but the source
    state is on the other machine.
-   `b` (bookmarks), `d` / `sesh delete`, `d`+match / `sesh clean`, `m`
    / `sesh move` --- mutations to the mirror don't propagate back.
-   `sesh bookmarks` and `sesh sessions --bookmarked` --- bookmarks are
    local-mode state and refer to sessions on this machine, not to the
    mirrored hosts.

Provider entry-points respect aggregation mode via the new constructor
parameters `base_dir` and `host` (see `src/sesh/providers/*.py`). The
multiplexing layer is in `discovery._discover_aggregated()`.

## Search

`sesh search` (and the TUI's `Enter` full-text search) is implemented in
`search.py`. `ripgrep_search` finds transcript hits; `search_sessions` joins
them to the session index, adds title matches, and ranks. The TUI's `Enter`
search calls `search_sessions` too, so its rows are in the same order; each
reads `[badge] age  project — title · snippet` (no snippet for a title-only
match). A selected row resolves to the discovered session
(`app._session_for_search_result`), so the details header, resume, bookmark,
and delete act on the real session; a hit in a session discovery does not know
falls back to a minimal session rebuilt from the matched file.

-   **One matcher.** `search._Matcher` is the single definition of "this text
    matches the query" for every provider: case-insensitive, a literal string
    unless the query contains regex metacharacters (the same rule that decides
    ripgrep's `-F`). ripgrep and SQLite `LIKE` are only prefilters; the
    matcher always decides, on extracted text. `LIKE` cannot narrow a regex
    query, so the SQLite paths then scan every row (`_like_filter`). A regex
    ripgrep accepts but Python's `re` cannot compile (e.g. `\p{L}`) leaves
    the matcher *unverified*: raw ripgrep hits are kept and no title matches.
    The SQLite paths have no ripgrep prefilter, so there an unverified
    matcher selects no rows (`_like_filter` returns `0`); a query neither
    engine can compile (e.g. an unbalanced `(`) therefore matches nothing.
-   **Text-only matching.** A hit counts only if the query appears in text the
    transcript renders (message text, tool input/output, thinking). Raw
    transcript lines also hold base64 payloads (Codex `encrypted_content`,
    Claude thinking `signature`s, inline images) that a short query matches by
    chance, plus envelope metadata (ids, `cwd`). Per provider:
    -   Claude, Codex, Copilot, pi (JSONL): `_entry_texts` extracts one
        record's text. ripgrep runs with `-m 1`, so it reports only a file's
        first raw match; when that record's text does not match,
        `_first_text_match` continues down the same file. Claude records whose
        `type` is not `user`/`assistant`/absent are skipped (an
        `api-request-blob` holds the raw request, skill listings included), as
        are Codex `user`/`developer`/`system` response items (injected
        instructions; a typed prompt is the `user_message` event).
    -   Gemini, Cline, Antigravity: a matched line cannot be judged alone
        (pretty-printed JSON; rewound agy steps), so each candidate file is
        loaded through the provider's own message loader
        (`_document_snippet`).
    -   opencode (SQLite and legacy JSON) and Cursor `store.db`: matched on the
        extracted part/blob text. Cursor `.txt` transcripts are plain text.
-   **Not projected:** JSONL hits are per record, so a hit inside a rewound
    Claude/Codex/pi branch still counts. Flat-format Codex rollouts from 2025
    (no `payload` wrapper) are searchable although the Codex provider renders
    no messages for them.
-   **Titles and ranking.** `search_sessions` gives each hit its session's
    `title` and `timestamp` (file mtime when the session is not in the index),
    adds sessions whose title matches but whose transcript did not as
    title-only results (`matched_line` empty), and sets `matched_in`
    (`title` / `content`). `rank_results` orders title matches first, then
    most recently active. `sesh search` discovers fresh via `_refresh_index`,
    emits `id` alongside the older `session_id`, and applies
    `--provider`/`--project`/`--since`/`--until`, then `--limit`.
    `--titles-only` skips ripgrep entirely. `sesh clean <query>` uses
    `ripgrep_search` alone: transcript text only, never titles.

`sesh search` is aggregation-aware: in aggregation mode it runs one
ripgrep per host subtree and every `SearchResult` carries a `host`
field. The local-mode JSON output also includes `host` (always `null`).

**Caveats for v1:**

-   Cursor IDE sessions need the macOS `~/Library/Application Support/`
    workspace storage path mirrored under `{host}/Library/...` to be
    visible; CLI agent sessions in `{host}/.cursor/chats/` work
    out-of-the-box.
-   opencode lives under `.local/share/opencode` rather than a
    top-level dotdir, so the mirror needs that subpath
    (`{host}/.local/share/opencode/`).
-   Cline is a plain top-level dotdir (`{host}/.cline/data/`), so it needs
    no Cursor-style `Library/` caveat.
-   agy lives inside the Gemini dotdir (`{host}/.gemini/antigravity-cli/`),
    so mirroring `.gemini/` covers both. A mirrored index copied while agy
    was running may carry a `-wal` without its `-shm`; it is then read at its
    last checkpoint.

## Agent skill

`skills/sesh/` (`SKILL.md` + `references/recipes.md`) is an Agent Skills
skill for agents driving the CLI. It ships in the repo but not in the wheel;
users symlink it into their agent's skills directory. When a PR adds, renames,
or changes the default of a CLI subcommand or flag (especially the content
visibility flags), update the skill in the same PR. Keep it user-agnostic: no
machine-specific paths and no dependencies on skills sesh does not ship.

## Plans

Lightweight execution plans live in `.plans/` to capture the logic of
features, bugfixes, and rollouts. See `.plans/README.md` for full
conventions.

-   `.plans/active/` -- current or paused work
-   `.plans/done/` -- completed work kept for reference
-   Files use sortable names: `YYYY-MM-DD-short-topic.md`
-   Plans include scope, rationale, rollout order, risks, and validation
    commands
-   Put metadata (Status / Type / Owner / Branch / Created / Updated) in
    YAML front matter
-   Prefer importing and normalizing Claude Code plans over hand-writing
    from scratch
-   Update the plan file as decisions change; move to `.plans/done/`
    when complete

## Testing

Tests live in `tests/` and use pytest. Install dev dependencies first:

```bash
uv sync --extra dev
```

Run the full suite:

```bash
uv run pytest -q tests
```

Run only unit tests or integration tests:

```bash
uv run pytest tests/unit
uv run pytest tests/integration
```

**When to run tests:** Run the full suite after any change to source
files under `src/sesh/`. Integration tests marked `requires_rg` need
`rg` on PATH; the Textual smoke tests need a working terminal
environment.

### Test layout

-   `tests/conftest.py` -- shared fixtures that redirect all
    provider/cache paths to `tmp_path` so tests never touch real user
    data
-   `tests/helpers.py` -- JSONL/SQLite fixture factories and model
    constructors (`write_jsonl`, `create_store_db`, `make_session`,
    `make_message`, `make_index`)
-   `tests/unit/` -- fast, isolated tests for models, cache, providers,
    search, CLI commands, app helpers, and move orchestration
-   `tests/integration/` -- tests that exercise CLI JSON endpoints
    end-to-end, run real `rg` searches, or use Textual's pilot API

### Conventions

-   All path-dependent modules are monkeypatched via `conftest.py`
    fixtures (`tmp_cache_dir`, `tmp_claude_dir`, `tmp_codex_dir`,
    `tmp_cursor_dirs`, `tmp_gemini_dir`, `tmp_search_dirs`,
    `tmp_move_dirs`). Always use these instead of touching real
    home-directory paths.
-   An autouse `tmp_agy_dir` fixture points the agy provider and agy search
    at an empty tmp store, because discovery, move, and search construct every
    provider; without it a test that does not stub `AgyProvider` would read or
    rewrite the real `~/.gemini/antigravity-cli`.
-   An autouse `isolate_cache_files` fixture points the cache file
    constants (`CACHE_FILE`, `INDEX_FILE`, `PROJECT_PATHS_FILE`) in both
    `sesh.cache` and `sesh.move` (which copies them at import) at
    `tmp_path`, matching `tmp_cache_dir` / `tmp_move_dirs`. Without it a
    test that reaches discovery or a move without those fixtures would
    rewrite or delete the real `~/.cache/sesh/` files.
-   An autouse `isolate_app_preferences` fixture stubs
    `load_preferences`/`save_preferences` on the app module so tests
    never read or write real preference files.
-   Prefer deterministic synthetic fixtures over real user data.
-   When adding a new provider, add corresponding test files under
    `tests/unit/` following the existing naming pattern
    (`test_provider_{name}_metadata.py`, `test_provider_{name}_move.py`,
    etc.).

## Dependencies

-   `textual` -- TUI framework (the only runtime dependency)
-   `ripgrep` (`rg`) -- for full-text search (must be on PATH)
-   `pytest`, `pytest-asyncio` -- test framework (dev dependency only)

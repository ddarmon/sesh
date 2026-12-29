# sesh

Browse and search Claude Code, Codex, Cursor, Copilot, pi, Gemini CLI,
opencode, Cline, and Antigravity CLI sessions in the terminal.

`sesh` is a TUI that discovers session logs from multiple LLM coding
assistants, lets you browse them by project, read message threads, and
full-text search across all of them.

It also has a CLI that outputs JSON, so LLM agents can query session
history programmatically.

Inspired by [Claude Code UI](https://github.com/siteboon/claudecodeui).

![sesh screenshot](assets/screenshot.png)

## Install

Install directly from GitHub:

```
uv tool install git+https://github.com/ddarmon/sesh
```

Or from a local clone:

```
uv tool install /path/to/this/repo
```

To reinstall after changes:

```
uv tool install --force --reinstall /path/to/this/repo
```

Or run without installing:

```
uv run --directory /path/to/this/repo sesh
```

Requires Python 3.10+ and
[ripgrep](https://github.com/BurntSushi/ripgrep) for full-text search.

## Platform support

Developed and tested on macOS. The codebase uses `pathlib.Path` and
`shutil.which()` throughout, so most of it is platform-agnostic.

**Linux** -- Should work out of the box. The Claude Code, Codex, Cursor,
Copilot, pi, Gemini, opencode, Cline, and Antigravity CLI data directories
use the same paths as macOS (`~/.claude`, `~/.codex`, `~/.cursor`,
`~/.copilot`, `~/.pi`, `~/.gemini`, `~/.local/share/opencode`,
`~/.cline/data`, `~/.gemini/antigravity-cli`).
Textual and ripgrep both support Linux.

**Windows** -- Partially supported. The core TUI and CLI will run, but
the Cursor provider's workspace storage path may not resolve correctly
(it defaults to a Linux-style path instead of `AppData/Roaming/Cursor`
on Windows). Claude Code, Codex, Copilot, pi, Gemini, opencode, Cline,
and Antigravity CLI path resolution should work via `Path.home()`. Ripgrep is available on Windows via `winget` or
`choco install ripgrep`.

## Usage

### TUI

Launch with `sesh`. The TUI loads sessions in the background and
populates a project tree on the left. Select a session to view its
messages on the right. A compact details header above the transcript
shows the provider, model, project, aggregation host, full session id,
start/end time and duration, message and sub-agent counts, context and
cumulative token totals, and the resume command when the session is
resumable. Session labels show relative timestamps ("2h ago",
"yesterday") and session durations ("\~45m", "\~2h") for recent
sessions. View preferences -- provider filter, sort mode, and visibility
toggles -- persist across launches.

#### Reading and navigating a transcript

The message pane is a list of message cards, not a scrolling log, so
nothing is silently truncated. A long body is shown as a bounded preview
with an explicit omission marker (`… 4,280 more characters`); press
`Enter` on the selected card to expand it to the complete content and
`Enter` again to collapse it. `C` always copies the **full** message
(never the preview). Move the selection with `↑`/`↓` (or `j`/`k`),
`Home`/`End` for the ends, and `Tab` to move focus between the tree and
the transcript.

Press `n` to open transcript find; it shows a live `3 / 17` match
counter, scrolls the active match into view, and distinguishes it from
the other highlights. `n` (or `Enter`/`↓` in the find box) advances to
the next match and `N` (or `↑`/`Shift+Enter`) steps back, both wrapping
around. Find searches complete message bodies -- including tool,
thinking, and sub-agent content -- so a hit inside a collapsed card or
sub-agent block is revealed automatically. `Esc` closes find and returns
focus to the transcript. Expansion state and the active match are keyed
by message identity, so they survive the `t`/`T`/`a` visibility toggles
and live updates.

#### Keybindings

| Key      | Action                                                     |
| -------- | ---------------------------------------------------------- |
| `/`      | Focus the search bar                                       |
| `Escape` | Clear search and return to full tree                       |
| `f`      | Cycle provider filter (All/Claude/Codex/Cursor/Copilot/pi/Gemini/opencode/Cline/Agy) |
| `o`      | Open/resume the selected session in its CLI                |
| `v`      | Open the selected session in the browser viewer             |
| `L`      | Toggle a live-updating browser view                         |
| `e`      | Export session to clipboard as Markdown                    |
| `d`      | Delete the selected session, or the whole panel on a grouped row (with confirmation) |
| `m`      | Move selected project path (full or metadata-only)         |
| `Tab`    | Move focus between the session tree and the transcript      |
| `↑`/`↓`  | Move the message selection (also `j`/`k`; `Home`/`End` jump) |
| `Enter`  | Expand / collapse the selected message or sub-agent block   |
| `C`      | Copy the full selected message to the clipboard             |
| `n`      | Open transcript find / jump to next match                   |
| `N`      | Jump to the previous transcript match                       |
| `t`      | Toggle tool call/result visibility                         |
| `T`      | Toggle thinking/reasoning visibility                       |
| `h`      | Toggle hidden records (system prompt, injected text)       |
| `a`      | Toggle provider-native sub-agent thread visibility         |
| `F`      | Toggle fullscreen message pane                             |
| `g`      | Toggle grouping of sesh-panel sessions                     |
| `P`      | Open the selected session's panel in sesh-panel            |
| `S`      | Open Terminal-tab snapshots (macOS only)                   |
| `?`      | Show keyboard shortcuts help                               |
| `q`      | Quit                                                       |

Press `?` at any time to see all keyboard shortcuts:

![Help screen showing keyboard shortcuts](assets/help-screen.png)

Press `F` to toggle fullscreen reading mode, which hides the session
tree and expands the message pane to fill the terminal:

![Fullscreen message view with Full:ON in the status
bar](assets/fullscreen-view.png)

#### Search

-   **Filter-as-you-type**: Typing in the search bar instantly filters
    the tree by project name and session summary.
-   **Full-text search**: Press `Enter` to search transcript text across
    all providers. Only text the transcript shows is matched (messages,
    tool calls and results, thinking), so encoded payloads and record
    metadata never produce a hit. Sessions whose title matches come
    first, then the most recently active; each row shows the provider
    badge, age, project, session title, and the matched text.

![Search results for "authentication" across
providers](assets/search-results.png)

#### Provider badges

Each project in the tree shows which providers have sessions for it:

-   `C` -- Claude Code
-   `X` -- Codex
-   `U` -- Cursor
-   `P` -- Copilot
-   `π` -- pi
-   `G` -- Gemini CLI
-   `O` -- opencode
-   `L` -- Cline
-   `A` -- Antigravity CLI (`agy`)

Example: `myproject [C,X:12]` means 12 sessions from Claude and Codex.

### CLI

All subcommands output JSON to stdout. Run `sesh refresh` first to build
an index, then query it. Add `--aggregation-root PATH` (or set
`SESH_AGGREGATION_ROOT` in the environment) to any command to browse a
multi-host aggregation tree instead of the local `$HOME` --- see
[Aggregation mode](#aggregation-mode-cross-machine-browsing).

```
sesh refresh                              # discover sessions, build index
sesh doctor                               # diagnose providers (JSON)
sesh doctor --human                       # human-friendly diagnostic report
sesh doctor --provider claude --strict    # CI-friendly focused diagnostics
sesh projects                             # list all projects
sesh sessions                             # list all sessions
sesh sessions --project /path/to/project  # filter by project
sesh sessions --provider claude           # filter by provider
sesh sessions --since 2026-06-01          # only sessions on/after a date
sesh sessions --until 2026-06-10          # only sessions on/before a date
sesh sessions --limit 5                   # the 5 newest sessions
sesh sessions --bookmarked                # only bookmarked sessions
sesh stats                                # aggregate session statistics
sesh stats --provider claude              # stats for one provider
sesh stats --project /path/to/project     # stats for one project
sesh messages <session-id>                # read messages
sesh messages last                        # messages for the most recent session
sesh messages <session-id> --summary      # user messages only
sesh messages <session-id> --limit 10     # first 10 messages
sesh messages <session-id> --include-tools  # include tool calls/results
sesh messages <session-id> --full         # include tools + thinking
sesh messages <session-id> --include-hidden  # include the system prompt + injected text
sesh search "some query"                  # search titles + transcript text, ranked
sesh search "some query" --titles-only    # session titles only
sesh search "some query" --provider claude --project /path  # filter results
sesh search "some query" --since 2026-06-01 --limit 10      # newest 10 since a date
sesh bookmarks                            # list bookmarked sessions
sesh delete <session-id>                  # delete a session by ID, and its whole panel if it is in one
sesh delete <session-id> --session-only   # delete just this session and keep the rest of its panel
sesh delete last                          # delete the most recently active session
sesh delete last --provider pi            # delete the most recent pi session, and only that session
sesh delete <session-id> --history        # also remove its prompt-history entries
sesh clean "some query" --dry-run         # preview matching sessions to delete
sesh resume <session-id>                  # resume in provider CLI
sesh resume last                          # resume the most recent session
sesh export <session-id> --format json    # export session transcript
sesh export <session-id> --format html -o out.html  # self-contained HTML (Markdown + LaTeX)
sesh export <session-id> --full           # export with tools + thinking
sesh export <session-id> --no-agents      # exclude provider-native sub-agent transcripts
sesh export last -o transcript.md         # export the most recent session to a file
sesh export <session-id> --summary        # only the user's messages
sesh export --batch < sessions.jsonl      # many sessions in one run (see below)
sesh view <session-id>                    # render as HTML + open in the browser
sesh follow <session-id>                  # live-updating HTML; Ctrl-C to stop
sesh view last --full                     # view most recent, incl. tools + thinking
sesh view <session-id> --no-agents        # hide provider-native sub-agent transcripts
sesh view <session-id> --no-open          # write the HTML file, just print its path
sesh view --file /path/archive/abc.jsonl  # render a loose/archived transcript (no index)
sesh export --file /path/abc.jsonl --format html -o out.html  # archived transcript → HTML
sesh move /old/path /new/path --dry-run   # preview project move changes
sesh move /old/path /new/path             # full move + metadata rewrite
sesh move /old/path /new/path --metadata-only  # metadata rewrite only
sesh snapshot save                         # capture Terminal.app tabs
sesh snapshot list                         # list saved snapshots
sesh snapshot show <id>                    # full snapshot JSON
sesh snapshot reopen <id> --dry-run        # preview restore plan
sesh snapshot reopen <id> --all            # reopen incl. plain shells
sesh snapshot delete <id> --force          # delete a snapshot
```

Run `sesh --help` or `sesh <command> --help` for full details.

### Reading many sessions from a program

To read many sessions from a program, pass them to `sesh export --batch`, one
JSON object per line, and get one JSON object per line back. It takes seconds
where one command per session takes minutes.

```bash
sesh refresh
sesh sessions --ungrouped --since 2026-12-01 | jq -c '.[]' | sesh export --batch
```

Each input line needs `provider` and `id`, and can name a `host` in the
cross-machine view. Each output line has `format` (now 1), those three fields,
`project_path`, `summary` (its title), `model`, `timestamp`, `messages` and, if
there are any, `subagents`. A session that cannot be read in full has `error`
instead of `messages`, and the rest continue. If only sub-agents could not be
read, `subagents_error` says so (except a Codex sub-agent file that cannot be
opened at all: nothing else links it to its session). A session stored in several files gets a line
for each; one file listed under two projects, through a symlink, gets one line,
with the first project. An ID given without `host` matches every host. The content
flags of `export` apply; `--include-tool-calls` adds tool calls without their
results, which are usually most of the text. Check `format`, not the sesh
version: it changes only if a field changes meaning or goes away.

### HTML rendering (Markdown + LaTeX)

`sesh export --format html` and the `sesh view` convenience command render
a session as a **self-contained HTML page** with Markdown, fenced-code
syntax highlighting, and **LaTeX math** (`$…$`, `$$…$$`, `\(…\)`, and
`\[…\]` are all recognized) — so sessions read the way they do in
ChatGPT/Claude.

The renderer (KaTeX, markdown-it + markdown-it-texmath, highlight.js) is
**vendored and inlined** into the output, so the file works completely
offline from `file://` — no network, no CDN. `sesh view <id>` writes the
page to a stable per-session cache path and opens it in your default browser;
`--no-open` just prints the path. Both honor the usual `--include-tools` /
`--include-thinking` / `--full` toggles.

The page opens with a details header (provider, model, project, host,
session id, times, message/sub-agent counts, and token totals) and a
sticky reader toolbar with a **transcript find** box (`/` focuses it;
`Enter` / `Shift+Enter` navigate) and a message count — both work from
`file://` with no server. Every message and sub-agent block has a stable
DOM anchor, so a `#anchor` link highlights and scrolls to that message.
(For full-body copy, use the TUI's `C` or `sesh export`.)

From the TUI, press `v` to open the selected session in the same browser
viewer while honoring the current tools, thinking, and sub-agent toggles.
Press `L` to start a **live browser view** instead: sesh serves a private,
tokenized `127.0.0.1` URL and the page polls for new messages while the TUI
is running. The live toolbar adds a status indicator, **Pause/Resume**,
**Follow**, and **Refresh** controls; new content streams in without a page
reload while scroll position and expanded sections are preserved. Press `L`
again to stop the server. Live mode works with all providers; in aggregation
mode it follows the mirrored files, so update latency tracks your sync
schedule.

Both commands also accept `--file <path.jsonl>` in place of a session ID,
which renders a **loose Claude Code transcript directly by path** —
bypassing the index entirely. This is the way to view an archived or
copied `.jsonl` that has been deleted from `~/.claude/projects/` and so
has no index entry (the session id, project path, model, and token
counts are recovered from the file's own records). `--file` currently
assumes Claude JSONL format.

### Sub-agent transcripts

Claude Code and Codex both record their native sub-agent runs, and sesh
renders each one as a collapsible thread — headed
`⑂ {type} — {description} · N msgs` — spliced into the parent transcript
at its spawn point, with its interior honoring the same tool/thinking
toggles as the main thread. Agent transcripts are read lazily the first
time you reveal them, so selecting a session never blocks on parsing
them while they are hidden. Press `a` in the TUI to toggle them; on the
CLI `sesh view`/`sesh export` show them by default and `--no-agents`
suppresses. Session tree labels gain a `⑂N` badge, `sesh sessions`
output includes `subagent_count`, and full-text search hits inside a
sub-agent are attributed to the parent session, marked `⑂` in the TUI,
and carry an `agent_id` in `sesh search` JSON. Opening a `⑂` search hit
while sub-agent threads are hidden auto-shows them for that session
(status bar reads `Agents:AUTO`).

### System prompts and hidden records

Coding-agent CLIs send the model more than what you type: a system
prompt, plus text they inject along the way. sesh keeps these out of the
transcript by default and shows them as **hidden records** when you press
`h` in the TUI or pass `--include-hidden` to `messages`, `export`,
`view`, or `follow`. Hidden records are headed `Hidden · …` and carry
`"hidden": true` in JSON output.

Where the CLI wrote its system prompt to disk, it is the first record of
the session, headed `Hidden · system prompt` (`"label": "system prompt"`
in JSON), and is shown again only if its text changes mid-session:

| Provider    | Source                                                    |
| ----------- | --------------------------------------------------------- |
| Claude Code | `api-request-shape` records (Claude Code 2.1.301+)        |
| Codex       | `base_instructions` in the rollout header (older: `instructions`) |
| Copilot     | `system.message` events                                   |
| Cline       | `system_prompt` in the transcript document                |
| pi          | the `role: "system"` message (recent pi versions)         |

For Claude Code 2.1.301+, hidden records also include the messages
Claude Code sent the model without writing them to its own transcript:
mid-conversation system messages (the environment description, the
skills list, nudges), shown as `Hidden · system` at the point they were
sent, and the reminder blocks placed in front of your prompt (your
`CLAUDE.md` contents, git status), shown as `Hidden · user` just before
that prompt. They come from the request log Claude Code keeps in the
session file; sesh does not rebuild whole API requests from it.

Sessions written before a CLI started recording its prompt show none.
Codex's injected `developer` messages are hidden records too. Not
covered: sub-agent threads, the tool definitions some CLIs store beside
the prompt, and opencode, Gemini CLI, Antigravity, and Cursor, which do
not store the prompt (Cursor is unchecked). Search never matches the
system prompt, since nearly every session of a provider shares it.

### Session statistics

`sesh stats` aggregates the index into per-provider and per-project
rollups plus an overall totals block. Each rollup reports the session
count, total `output_tokens`, total `cumulative_input_tokens` (falling
back to `input_tokens` for sessions without a cumulative figure), and
the earliest/latest session timestamps. Sessions without token data
(e.g. Cursor) still count toward `sessions` but are tracked separately
via `sessions_with_tokens`, so token averages stay honest. Use
`--provider` / `--project` to narrow the input set. In aggregation mode
each per-project rollup carries a `host` field, and identical paths on
different hosts stay separate.

### Move project paths

Use `m` in the TUI on a project or session node to move that project's
path. The dialog supports:

-   **Full Move**: moves files on disk and updates provider metadata.
-   **Metadata Only**: updates provider metadata only, for projects
    already moved manually.

CLI equivalent:

```
sesh move <old-path> <new-path>
sesh move <old-path> <new-path> --metadata-only
sesh move <old-path> <new-path> --dry-run
```

### Terminal tab snapshots (macOS only)

Press `Shift+S` in the TUI (or use `sesh snapshot save`) to capture
every open Terminal.app tab --- its working directory and the resume
command for any coding-agent session running inside it (Claude Code,
Codex, Cursor, Copilot, Gemini, pi, opencode, or agy). Reopen the snapshot
later to restore the same set of tabs, each one resumed against the
same session.

Resume metadata is resolved at capture time, starting from the agent
process running in each tab: the CLI's own record of the session that
process has open (Claude Code, Copilot, agy), then a session id on its
command line. When neither exists, sesh infers the session from which one
was active in that directory since the process started, or from the
scrollback, and marks the result as a guess (`"guess": true` in the
snapshot, `(guessed session)` in the reopen preview). A tab it cannot
resolve is saved without a resume command.

```
sesh snapshot save                  # capture; prints id and counts
sesh snapshot list                  # JSON array of saved snapshots
sesh snapshot show <id>             # full snapshot JSON
sesh snapshot reopen <id> --dry-run # preview restore plan
sesh snapshot reopen <id>           # spawn one Terminal tab per session
sesh snapshot reopen <id> --all     # also reopen plain shell tabs
sesh snapshot delete <id> --force   # delete a saved snapshot
```

Snapshots live under `~/.local/share/sesh/snapshots/` (or
`$XDG_DATA_HOME/sesh/snapshots/`). On platforms without Terminal.app
support, the CLI exits with an error and the TUI shows the unsupported
message in the status bar. If `osascript` cannot talk to Terminal.app
(for example, macOS has not granted Automation permission to control
Terminal), capture and reopen fail with osascript's error message (the
CLI exits non-zero) rather than saving an empty snapshot.

### Aggregation mode (cross-machine browsing)

`sesh` can browse sessions from multiple machines through a read-only
**aggregation mode**. Point it at a directory containing one mirrored
`$HOME` per host (each immediate subdirectory) and one `sesh` invocation
surfaces sessions from all of them in a single tree:

```
$SESH_AGGREGATION_ROOT/
  laptop/
    .claude/projects/...
    .codex/sessions/...
    .pi/agent/sessions/...
    .gemini/tmp/...
    .gemini/antigravity-cli/...
    .cline/data/...
  desktop/
    .claude/projects/...
    ...
```

Sync is your responsibility (rsync, Syncthing, Dropbox, whatever) ---
`sesh` does not push or pull. A typical rsync on the aggregator machine:

```
rsync -a --delete user@host2:.claude/  $SESH_AGGREGATION_ROOT/host2/.claude/
rsync -a --delete user@host2:.codex/   $SESH_AGGREGATION_ROOT/host2/.codex/
rsync -a --delete user@host2:.pi/      $SESH_AGGREGATION_ROOT/host2/.pi/
rsync -a --delete user@host2:.gemini/  $SESH_AGGREGATION_ROOT/host2/.gemini/
rsync -a --delete user@host2:.cline/   $SESH_AGGREGATION_ROOT/host2/.cline/
rsync -a --delete user@host2:.local/share/opencode/  $SESH_AGGREGATION_ROOT/host2/.local/share/opencode/
```

Enable with either the env var (ambient default for scripts/cron) or the
CLI flag (per-invocation override):

```
SESH_AGGREGATION_ROOT=$HOME/sesh-agg sesh
sesh --aggregation-root $HOME/sesh-agg sessions
```

In aggregation mode:

-   Every project and session JSON entry carries a `host` field (the
    name of the per-host subdirectory).
-   The TUI tree shows `[host] project-name`; the status bar shows
    `Agg:{N hosts}`.
-   Identical project paths on different hosts stay separate (two
    entries, one per host).
-   The on-disk index (`~/.cache/sesh/index.json`) is owned by
    local-mode runs and is not overwritten --- aggregation queries
    always rebuild from the source tree.
-   Resume, delete, clean, move, and bookmark actions are disabled
    (mutations would only affect the local mirror; the next sync would
    overwrite them, and resume needs the source host's CLI state
    anyway).

### Using with LLM agents

The CLI is designed so that an LLM agent (like Claude Code or Codex) can
explore your session history via Bash. The agent can run `sesh --help`
to learn the commands, then query as needed. Some things to try:

**"What was I working on last week?"**

The agent can list recent sessions across all projects and read their
summaries:

```
sesh refresh
sesh sessions --since 2026-02-09 --limit 20   # newest first
sesh messages last --summary                  # or any <session-id>
```

**"Find all sessions where I worked on authentication"**

Search covers session titles and transcript text. Each result carries
the session `id`, `title`, `timestamp`, where the query matched
(`matched_in`), and a snippet; title matches come first, then the most
recently active:

```
sesh search "authentication" --limit 10
sesh messages <session-id> --limit 20
```

If transcripts could not be searched (ripgrep is missing, rejects the
pattern, or runs out of time), `search` and `clean` print the reason and
exit with status 1. An empty list means nothing matched. Put `--` before a
query that starts with a dash.

**"Summarize what I did in a specific project"**

Filter sessions by project, then read through them:

```
sesh sessions --project /path/to/project
sesh messages <session-id> --summary   # repeat for each session
```

**"Which providers did I use for a topic?"**

Search returns the provider for each match, so the agent can group
results by provider to compare how different tools were used for the
same topic.

#### Agent skill

`skills/sesh/` is an [Agent Skills](https://agentskills.io) skill that
teaches an agent to use the CLI well: narrow before loading transcripts,
page through messages rather than trusting a partial read, choose the
content visibility flags (`--include-tools`, `--include-thinking`,
`--full`, `--include-hidden`, `--no-agents`) that match the request and
say which content an export contains, and preview destructive commands
with `--dry-run`. It is not part of the installed package; link it from
a clone into your agent's skills directory, e.g. for Claude Code:

```
ln -s /path/to/this/repo/skills/sesh ~/.claude/skills/sesh
```

Other agents that read the same `SKILL.md` format take the same directory
in their own skills location.

## Providers

### Claude Code

Reads `~/.claude/projects/` JSONL files. Resolves project paths from the
`cwd` field in session entries. Groups sessions by conversation thread
(first user message UUID) and shows only the latest from each group.
Extracts summaries from `type: "summary"` entries, falling back to the
last user message.

### Codex

Reads `~/.codex/sessions/YYYY/MM/DD/*.jsonl`, and the `*.jsonl.zst` files
Codex can turn idle sessions into. Searching those is usually faster with the
`zstd` command installed. Supports two formats:

-   **New format**: First line has `type: "session_meta"` with `cwd` in
    the payload.
-   **Legacy format**: Extracts `<cwd>` from `<environment_context>` XML
    in response items.

### Cursor

Reads `~/.cursor/chats/{md5(project_path)}/*/store.db` SQLite databases.
Discovers sessions by computing MD5 hashes of known project paths from
other providers. Returns empty gracefully if `~/.cursor/chats/` doesn't
exist.

### Copilot

Reads `~/.copilot/session-state/{uuid}/`. Each session directory
contains `workspace.yaml` (flat key-value metadata: `id`, `cwd`,
`summary`, timestamps) and `events.jsonl` (event log with
`user.message`, `assistant.message`, `tool.execution_start/complete`,
and session lifecycle events). Summaries come from workspace.yaml, with
fallback to the first user message.

### pi

Reads `~/.pi/agent/sessions/{encoded}/` JSONL files. The encoded
directory wraps the project path with leading and trailing `--` (e.g.
`/Users/me/proj` → `--Users-me-proj--`). Each session is one JSONL file
named `{ISO-timestamp}_{uuid}.jsonl`; the first line is a
`type:"session"` header carrying the cwd. The provider always recovers
the real cwd from that header, never from the encoded folder name.

### Gemini CLI

Reads `~/.gemini/tmp/{dir}/chats/session-*.json`. Each session is one
pretty-printed JSON document with `sessionId`, `projectHash`,
`startTime`, `lastUpdated`, `messages`, and an optional `summary`. The
`{dir}` component is either SHA-256 of the project cwd or a friendly
name from `~/.gemini/projects.json`. The hash is not invertible, so
project paths are resolved through `projects.json` (by name and by
hashing each listed path); unresolvable hash directories fall back to a
`gemini:{hash8}` display name. Sessions resume via
`gemini --resume <session-id>` run in the project directory (requires a
recent Gemini CLI --- verified on 0.46; 0.29 only accepted a per-project
index or `latest`). Unresolved `gemini:{hash8}` sessions are not
resumable, and Gemini is not covered by `sesh move`.

### opencode

Reads `~/.local/share/opencode/`. Two on-disk formats are supported and
merged (SQLite wins when a session ID appears in both):

-   **SQLite** (current opencode): `opencode.db` (or
    `opencode-{channel}.db`) with `session`, `message`, and `part`
    tables. The session row's `directory` column carries the real
    project path.
-   **Legacy JSON storage** (2025-era opencode):
    `storage/session/{projectID}/{sessionID}.json` session metadata,
    `storage/message/{sessionID}/*.json` message records, and
    `storage/part/{messageID}/*.json` content parts (an older nested
    `storage/part/{sessionID}/{messageID}/` layout is also handled).

Summaries come from the session `title`; tokens from per-assistant
message `tokens` blocks (input + cache read/write for context size,
summed `output` across turns). Resume uses `opencode --session <id>`.

### Cline

Reads the Cline VS Code extension's **`next` (SDK) bundle** store under
`~/.cline/data/` (honouring `CLINE_DATA_DIR`, then `CLINE_DIR`, the same
way Cline does). Each session is a directory
`sessions/{sessionId}/` holding a `{sessionId}.json` record and a
`{sessionId}.messages.json` transcript, both single JSON documents
parsed on demand. Project paths come from the record's `workspace_root`
(falling back to `cwd`); chat-mode sessions live in Cline's scratch
workspace and are grouped under a `cline:chat` pseudo-project.

Summaries come from `metadata.title` (falling back to the prompt);
cumulative tokens from `metadata.usage` and the last turn's context size
from the transcript's per-message `metrics` --- `metadata.tokensIn` /
`tokensOut` are ignored because they skip tool-call turns. Thinking
traces and real `tool_use` / `tool_result` blocks are both preserved.

Cline has no resume-by-id CLI, so **Cline sessions are not resumable**.
Deleting a session removes its directory, the directories of any sub-agent
children, and the corresponding rows in Cline's own `db/sessions.db` index;
`sesh move` rewrites `workspace_root` / `cwd` in both the JSON records and
that index. Discovery itself never reads the
database (it is redundant with the JSON and has a live writer).

The **`legacy` bundle's** store (the VS Code
`globalStorage/saoudrizwan.claude-dev/tasks/` tree) is deliberately not
read: the formats share nothing, and legacy discards reasoning traces
before they reach disk. A user still on that bundle sees no Cline
sessions in sesh.

### Antigravity CLI (`agy`)

Reads the Antigravity CLI store under `~/.gemini/antigravity-cli/`
(verified against agy 1.5.12; the provider id is `agy`). Each
conversation has a `brain/{id}/.system_generated/logs/transcript_full.jsonl`
transcript, one JSON record per step, which is what sesh parses. Titles,
workspaces and sub-agent links come from agy's own
`conversation_summaries.db` index (read-only); a conversation agy has not
indexed falls back to the workspace recorded in its own
`conversations/{id}.db`, and one with no recoverable workspace is grouped
under an `agy:unknown` pseudo-project.

-   **Messages.** `USER_INPUT` records are unwrapped from
    `<USER_REQUEST>`; the metadata blocks agy appends are hidden records.
    `PLANNER_RESPONSE` records carry text, thinking and tool calls;
    `GENERIC` records are tool results, paired with their calls in order
    (agy stores no call id on them).
-   **Rewind.** The transcript is append-only: after `/rewind` the
    conversation continues from an earlier `step_index`, and sesh shows
    only the active branch. Token totals still count the abandoned steps.
-   **Sub-agents.** Each sub-agent is its own conversation; it is not
    listed, is counted on its root (`⑂N`), and renders as a thread with the
    `a` toggle. Search hits inside one are attributed to the root.
-   **Tokens.** Context is the last response's
    `input_tokens + cache_read_tokens`; output and cumulative input are
    summed over every response.
-   **Resume** uses `agy --conversation <id>`.
-   **Delete** mirrors agy's own delete (F4 in `/resume`): the `brain`
    directory, the conversation database, the index row and its search
    entries, and the entry in `jetbox_summaries_proto.pb`, for the
    conversation and its sub-agents. It also clears the `presence` lock,
    `annotations` file and `cache/` entries agy leaves behind. `--history`
    removes the `history.jsonl` entries that carry the conversation's
    `conversationId`; the prompt that started a conversation and prompts
    from `agy -p` runs are written without one and are kept.
-   **Move** rewrites the conversation's workspace URI everywhere agy
    keeps it: the protobuf metadata blob in `conversations/{id}.db` (agy
    rebuilds its index from this, so editing the index alone would revert
    on the next resume), the index row, `jetbox_summaries_proto.pb`,
    sub-agent sidecars, the `cache/` files, and the `workspace` of
    prompt-history entries. Paths inside recorded tool calls and tool
    output are left as they were. `settings.json`'s `trustedWorkspaces` is
    not edited, so agy asks once whether to trust the new location.

The protobuf blobs have no published schema. sesh edits them without one:
it walks the wire format and replaces only a field whose entire value is a
`file://` URI under the old path, copying every other byte through. If a
future agy release changes where the workspace is recorded, a move may no
longer stick; `sesh doctor` reports an index it cannot read.

Conversations of the Antigravity desktop app (a separate store) are not
read.

## Cache

Parsed session metadata is cached at `~/.cache/sesh/sessions.json`,
keyed by file path with mtime/size for invalidation. The CLI index is
stored at `~/.cache/sesh/index.json`. View preferences (provider filter,
sort mode, visibility toggles) and bookmarks are config data, stored by
default under `~/.config/sesh/` (`preferences.json`, `bookmarks.json`).

If `XDG_CACHE_HOME` / `XDG_CONFIG_HOME` are set to absolute paths, sesh
uses those instead of `~/.cache` / `~/.config`.

## Project structure

```
src/sesh/
  __init__.py        # version
  __main__.py        # python -m sesh
  cli.py             # argparse CLI with JSON subcommands
  app.py             # Textual TUI, layout, keybindings
  bookmarks.py       # bookmark persistence (load/save)
  panels.py          # sesh-panel membership files: grouping, whole-panel delete
  preferences.py     # view preference persistence (load/save)
  export.py          # shared Markdown/JSON/HTML rendering
  liveview.py        # private loopback server for live browser views
  viewcache.py       # stable, private HTML view cache
  discovery.py       # shared discovery logic (used by TUI and CLI)
  models.py          # Project, SessionMeta, Message, SearchResult, MoveReport
  move.py            # project move orchestration across providers
  cache.py           # JSON metadata cache + index
  search.py          # ripgrep full-text search
  providers/
    __init__.py      # SessionProvider base class
    claude.py        # Claude Code JSONL parser
    codex.py         # Codex JSONL parser
    copilot.py       # Copilot YAML+JSONL parser
    cursor.py        # Cursor SQLite parser
    pi.py            # pi JSONL parser
    gemini.py        # Gemini CLI JSON parser
    opencode.py      # opencode SQLite + legacy JSON parser
    cline.py         # Cline (next bundle) JSON parser
    agy.py           # Antigravity CLI JSONL parser + protobuf move/delete
  snapshots/         # Terminal.app snapshot core and backend
skills/sesh/         # agent skill for driving the CLI (not packaged)
```

## Optional panel grouping

When sesh-panel records several native sessions for one discussion, sesh
shows a single row labeled with the participant count. Press `P` to open
the local comparison, `o` to resume the displayed participant, or `g` to
show each session. Provider and project text filters in the tree show the
matching originals. On a local grouped row, press `d` to confirm deletion of
the listed sessions, their provider-managed children, saved panel conversation
and membership files. Unindexed members are identified and skipped. Close
native clients first. A running panel blocks deletion. The Codex session is
deleted first, because Codex can still have it loaded for about a minute after
it is closed: `sesh delete` waits for that, and the TUI asks you to try again,
with nothing deleted. Provider deletion is sequential and cannot be rolled
back. A later failure leaves earlier deletions in effect.
On the command line, `sesh delete` on any member deletes the whole panel,
also with `--force` and when `last` picked the member. With `--provider` or
`--session-only` it deletes only that session and keeps the rest of the panel.
`sesh clean` deletes only the sessions that match: it keeps a panel's other
sessions and saved answers, and does not check whether the panel is running. Prompt history cleanup is a separate checkbox. The cross-machine
view remains read-only. Press `g` before deleting just one member.

Press `g` before searching to see individual hits.

`sesh sessions` and `sesh search` return `panel_id`, `panel_members`, and
`panel_matches` for grouped rows. Pass `--ungrouped` for the original rows.
The sessions list uses the lead where available and the latest matching
timestamp. Search retains the top matching excerpt. Counts, exports,
bookmarks, token statistics and direct ID lookup continue to use native records.

Membership files live in `~/.local/share/sesh-panel/groups/` or
`$SESH_PANEL_HOME/groups/`. Each version 1 JSON file is named for its
panel ID and contains `version`, `id`, `lead` (a provider name), and `members`
(a mapping of provider names to session IDs). Aggregation reads each
mirrored home's default directory or `.pi/agent/sesh-panel-groups/`.
Only the membership files are needed to group mirrored sessions.

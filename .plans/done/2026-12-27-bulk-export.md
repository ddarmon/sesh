---
Status: done
Type: feature
Owner: Claude Code
Branch: feature/export-batch
Created: 2026-12-27
Updated: 2026-12-27
---

# Bulk export

## Rationale

`sesh sessions` lists sessions in bulk, but messages come one session per
command. Reading a 2,422-session archive that way takes about 11 minutes, so
two programs imported private code instead: pi-pulse (`sources/collect_sesh.py`,
pinned to one exact sesh version) and a nightly study's `history_reader.py`. In
one process the same archive takes 14 seconds.

## Design

`sesh export --batch` reads one JSON object per line from standard input
(`provider`, `id`, optional `host`) and prints one JSON object per line.

- **Input:** rows of `sesh sessions --ungrouped` work as they are. A malformed
  line fails the batch before any output. Repeats are answered once.
- **Errors:** a session that cannot be read gets an `error` field; the rest
  continue and the exit status stays 0. A failed sub-agent load is
  `subagents_error`, and the session's own messages are still there. Message
  loaders skip files they cannot read, so they report it through
  `sesh.read_errors`, which only batch export listens to.
- **Copies:** a session stored in several files gets a line for each. The same
  file reached through a symlink counts once.
- **Compatibility:** each line has `"format": 1`. Raise it only when a field
  changes meaning or goes away. Programs check it, not the sesh version.
- **Speed:** one provider object per host for the whole run. Codex and agy scan
  every file before loading sub-agents, and that must not repeat per session.
- **New content flags**, also for a single export: `--include-tool-calls`
  (calls without results: 18 MB against 322 MB over 14 days) and `--summary`.

## Decision log

- 2026-12-27, David: an option on `export`, not a separate command. It reuses
  export's message format.
- 2026-12-27, David: pi-pulse drops its one-at-a-time CLI path. It will need
  the first release with `--batch`. With an older sesh it runs without session
  history and records the gap.

- 2026-12-27, independent review: unreadable sessions came back as empty ones
  (fixed as above); error lines now identify the copy; lines carry `summary`.

## Rollout order

1. This command, tests and docs; release v0.29.0. Then update the installed
   `sesh` skill, which must not name the option before it exists. (Done
   2026-12-27.)
2. pi-pulse: compare old and new output on the real archive, then switch and
   remove the version pin, the private reader and its cache. Update
   `check_downstream.sh`, which edits the pin. (Done 2026-12-27: byte-identical
   bundles for 7 and 30 days.)
3. The study. (Done 2026-12-27, while still paused: same messages in 2,270 of
   2,274 sessions. The other four are Codex sessions continued in a second
   file, where the old reader kept only one of the two.)

## Validation

- `uv run pytest -q tests`
- On the real archive, against the private readers of both programs: same user
  messages, same ordinary messages, same tool calls.

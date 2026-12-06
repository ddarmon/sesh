---
Status: done
Type: feature
Owner: David Darmon
Branch: feature/claude-injected-messages
Created: 2026-12-06
Updated: 2026-12-06
---

# Claude injected messages as hidden records

## Goal

Follow-up to `2026-12-06-system-prompt-records.md`. Show, in the transcript,
the messages Claude Code sent the model but did not write to its transcript,
using the request log in the session file (Claude Code 2.1.301+).

## Decision: no whole-request reconstruction

The original step 2 was to rebuild each API request exactly. Dropped after
measuring all 304 sessions with request records on one Mac (12,884 requests):

| Outcome | Requests |
| --- | --- |
| Rebuilt body matches the logged `requestDigest` | 4,098 |
| Every message recovered, digest differs | 8,468 |
| Not checkable | 304 |
| Shape record missing | 14 |

The digest rule that matched: SHA-256 of key-sorted compact JSON of
`{**params, **shape, "messages": [...]}` with each `cacheControl` marker set
at its path. Misses were concentrated in `querySource`
`repl_main_thread:outputStyle:custom` (9,458 requests); the cause was not
investigated. Message hashes use the same hash over `{role, content}`; a
message with no blob is a run of consecutive same-role transcript records with
string content wrapped as one text block. David judged the exact-request view
not worth carrying on an undocumented format; the injected messages are the
part that answers "what else did the model see".

## Implementation

-   `providers/claude_requests.py`: `RequestLog.add` takes `api-request` and
    `api-request-blob` records; `injected(abandoned)` walks the `base` / `keep`
    / `tail` chain and returns system- and user-role blobs in first-sent order.
-   `claude.get_messages` feeds the log in its existing single pass and tracks
    `requestRef` on assistant records to tell rewound requests from live ones.
-   `claude._injected_messages` makes the hidden records: reminder blocks rank
    just before the prompt they travelled with (same timestamp), system
    messages sit at the request time; text already rendered is skipped.
-   No discovery or cache change.

## Known rough edges

-   A background-task notification appears twice with hidden records on: once
    from the transcript record and once per `<system-reminder>`-wrapped copy
    that was sent.
-   Assistant blobs (the sent form of a model response) and user blobs holding
    only `tool_result` blocks are ignored.
-   Sub-agent files carry no request records.

## Validation

```bash
uv run pytest -q tests
uv run sesh messages last --provider claude --include-hidden --limit 20
```

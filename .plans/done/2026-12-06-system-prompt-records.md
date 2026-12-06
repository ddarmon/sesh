---
Status: done
Type: feature
Owner: David Darmon
Branch: feature/system-prompt-records
Created: 2026-12-06
Updated: 2026-12-06
---

# System prompt as a hidden record

## Goal

Show what a proxy between the CLI and the API would show, using only what the
provider CLIs already write to disk. Step 1 (this plan): the system prompt.
Step 2 (deferred, see below): exact per-request reconstruction for Claude Code.

## What each store holds

Checked on 2026-12-06 against the newest session of each provider on one Mac.

| Provider | Record | Notes |
| --- | --- | --- |
| Claude Code 2.1.301+ | `api-request-shape` (`shape.system`, `shape.tools`) | One per distinct shape; agent files carry none |
| Codex | `session_meta.base_instructions.text`; older `instructions` string | 160 / 96 of 478 rollouts; 222 have neither |
| Copilot | `system.message` events | Rewritten on resume with identical text |
| Cline | top-level `system_prompt` in `{id}.messages.json` | |
| pi | `role: "system"` message with `sections` and `toolsAdded` | 24 of 150 session files; written after the first user message |
| opencode 2.0 | `instruction_blob` / `instruction_state` | Fragments only (tool listing, skill guidance, date, environment), not the base prompt |
| Gemini, agy | nothing | agy protobuf blobs not inspected |
| Cursor | not checked | |

## Decisions (asked before implementation)

1.  **Visibility:** behind the existing hidden-records switch (`h`,
    `--include-hidden`); no new key, flag, or preference.
2.  **Tool definitions:** not shown in this step.
3.  **Codex `developer` messages:** shown as hidden records.
4.  **opencode:** left out.

## Implementation

-   `models.Message.label`, `SYSTEM_PROMPT_LABEL`, `system_prompt_message`,
    `hidden_label`; the three renderers and both JSON serializers use them.
-   Providers emit the prompt from `get_messages` only. The first prompt leads
    the transcript; a later one appears only when its text changes.
-   Codex drops the developer message that repeats the system prompt.
-   `search._message_texts` skips the prompt (matters for Cline, whose search
    goes through the message loader).
-   No cache change: discovery does not read these records.

## Not done

-   Sub-agent threads (Claude agent files have no shape records; Codex child
    headers are skipped with the copied parent context).
-   Tool definitions, opencode fragments.

## Step 2 (deferred): Claude request reconstruction

Measured on 17 sessions (2.1.301 to 2.1.337) in this repo's project directory:

-   `api-request` (one per model call) carries `params`, `shapeHash`,
    `cacheControl`, and a message delta: the first `keep` messages of request
    `base`, then `tail` (message hashes).
-   A hash is SHA-256 of `{role, content}` as compact JSON with sorted keys.
    It resolves to an `api-request-blob`, or to transcript records after
    merging consecutive same-role records and wrapping string content as one
    text block. That rule resolved 2,115 of 2,116 references.
-   Only `querySource: repl_main_thread` requests were seen; sub-agent, title,
    and compaction calls are unverified. The format is undocumented.

## Validation

```bash
uv run pytest -q tests
uv run sesh messages last --provider claude --include-hidden --limit 2
```

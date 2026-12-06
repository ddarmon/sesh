"""Messages Claude Code sent the model that its transcript does not hold.

Claude Code 2.1.301+ logs every model call in the session JSONL:

-   ``api-request`` — one per call. Its message list is a delta against an
    earlier request: the first ``keep`` messages of request ``base``, followed
    by ``tail``, a list of message hashes.
-   ``api-request-blob`` — a message, keyed by its hash, written only when the
    transcript's own ``user`` / ``assistant`` records do not already hold it
    in the form it was sent.

The blobs are therefore where injected text lives: mid-conversation
``role: "system"`` messages (environment, skill listing, nudges) and the
``<system-reminder>`` blocks Claude Code places in front of a typed prompt.
This module finds them and says when each was first sent. It does not rebuild
whole requests: a rebuilt request body matched Claude Code's logged
``requestDigest`` for only about a third of 12,884 requests measured, so
nothing here depends on that.

The format is internal to Claude Code and undocumented (measured against
2.1.300–2.1.337); malformed records are skipped.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class InjectedMessage:
    """A non-assistant request message found only in the request log."""

    role: str  # "system" or "user"
    texts: list[str]  # its text blocks, in order
    timestamp: str | None  # of the request that first sent it


class RequestLog:
    """The ``api-request`` / ``api-request-blob`` records of one session."""

    def __init__(self) -> None:
        self._requests: list[dict] = []
        self._blobs: dict[str, dict] = {}

    def add(self, entry: dict) -> bool:
        """Take *entry* if it is a request-log record; say whether it was."""
        rtype = entry.get("type")
        if rtype == "api-request":
            if isinstance(entry.get("id"), str) and isinstance(entry.get("tail"), list):
                self._requests.append(entry)
            return True
        if rtype == "api-request-blob":
            message = entry.get("message")
            digest = entry.get("hash")
            # Assistant blobs repeat a model response the transcript renders.
            if (
                isinstance(digest, str)
                and isinstance(message, dict)
                and message.get("role") in ("system", "user")
            ):
                self._blobs[digest] = message
            return True
        return False

    def injected(self, abandoned: set[str] = frozenset()) -> list[InjectedMessage]:
        """Injected messages in the order they were first sent.

        *abandoned* holds ids of requests on a rewound branch. A message is
        dropped only when no other request sent it: one first sent on an
        abandoned branch but still in a later request's context stays.
        """
        by_id: dict[str, list[str] | None] = {}
        first_sent: dict[str, str | None] = {}  # hash -> request timestamp
        live: set[str] = set()
        for req in self._requests:
            tail = [h for h in req["tail"] if isinstance(h, str)]
            base_id = req.get("base")
            keep = req.get("keep") if isinstance(req.get("keep"), int) else 0
            hashes: list[str] | None
            if base_id is None:
                hashes = tail if keep == 0 else None
            else:
                base = by_id.get(base_id)
                hashes = None if base is None or keep > len(base) else base[:keep] + tail
            by_id[req["id"]] = hashes
            timestamp = req.get("timestamp") if isinstance(req.get("timestamp"), str) else None
            for digest in tail:
                first_sent.setdefault(digest, timestamp)
            if req["id"] not in abandoned:
                # A broken base chain still vouches for its own tail.
                live.update(hashes if hashes is not None else tail)

        out: list[InjectedMessage] = []
        for digest, timestamp in first_sent.items():
            message = self._blobs.get(digest)
            if message is None or digest not in live:
                continue
            content = message.get("content")
            if isinstance(content, str):
                texts = [content]
            elif isinstance(content, list):
                texts = [
                    block["text"]
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ]
            else:
                texts = []
            texts = [t for t in texts if t.strip()]
            if texts:
                out.append(InjectedMessage(message["role"], texts, timestamp))
        return out

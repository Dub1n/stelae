"""Bounded read-only waits and a private client-visible progress buffer."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final, TypedDict

from .lifecycle import snapshot
from .mailbox import MAX_BYTES, Refusal, Result, Ticket, Wait, mailbox, result_in, workspace

BUFFER_COUNT: Final = 32
MESSAGE_BYTES: Final = 1024
STOP: Final = frozenset({"complete", "failed", "cancelled", "cleared", "blocker", "needs_input"})
_SECRETS = re.compile(
    r"(?is)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)|"
    r"bearer\s+\S+|(?:sk-|ghp_|github_pat_|xox[baprs]-|whsec_)[\w/+=.-]+|"
    r"[\"']?(?:api[_-]?key|password|secret|token)[\"']?\s*[:=]\s*(?:\"[^\"\n]*\"|'[^'\n]*'|\S+))"
)


class InvalidEvent(ValueError):
    """A coordinator tried to publish an unsupported event."""


class Message(TypedDict):
    sequence: int
    kind: str
    text: str
    truncated: bool
    source: str


class Snapshot(Result):
    messages: list[Message]
    cursor: str
    gap: bool
    has_more: bool


class WaitResult(Snapshot):
    timed_out: bool


def visible(text: str, limit: int = MAX_BYTES) -> tuple[str, bool]:
    """Remove terminal controls and recognizable secrets before clipping UTF-8."""
    clean = "".join(c for c in text if c in "\n\t" or ord(c) >= 32 and not 127 <= ord(c) < 160)
    data = _SECRETS.sub("[redacted]", clean).encode("utf-8", errors="replace")
    return data[:limit].decode("utf-8", errors="ignore"), len(data) > limit


def publish(ticket: Ticket, kind: str, text: str, *, source: str = "runner",
            target: Path | None = None) -> None:
    """Store one coordinator-side event for a running job."""
    if kind not in {"message", "blocker", "needs_input"} or source not in {"runner", "fixture"}:
        raise InvalidEvent("invalid visible event")
    shown, truncated = visible(text, MESSAGE_BYTES)
    with mailbox(target if target is not None else workspace(ticket.workspace)) as conn:
        row = conn.execute("SELECT state FROM jobs WHERE request_id=?", (ticket.request_id,)).fetchone()
        if row is None or row[0] != "running":
            raise Refusal("not_running")
        conn.execute("CREATE TABLE IF NOT EXISTS messages (request_id TEXT, seq INTEGER, "
                     "kind TEXT, text TEXT, truncated INTEGER, source TEXT, PRIMARY KEY(request_id,seq))")
        seq = conn.execute("SELECT coalesce(max(seq),0)+1 FROM messages WHERE request_id=?",
                           (ticket.request_id,)).fetchone()[0]
        conn.execute("INSERT INTO messages VALUES(?,?,?,?,?,?)",
                     (ticket.request_id, seq, kind, shown, truncated, source))
        conn.execute("DELETE FROM messages WHERE request_id=? AND seq<=?", (ticket.request_id, seq - BUFFER_COUNT))


def _cursor_scope(ticket: Ticket, target: Path) -> str:
    info = target.stat()
    identity = os.fsencode(target) + f"\0{info.st_dev}:{info.st_ino}\0{ticket.request_id}".encode()
    return hashlib.sha256(identity).hexdigest()[:32]


def _page(ticket: Wait, target: Path, key: str, timeout: float) -> Snapshot:
    after = 0
    if ticket.cursor is not None:
        prefix, number = ticket.cursor.split(":")
        if prefix != key:
            raise Refusal("invalid_cursor")
        after = int(number)
    with mailbox(target, read_only=True, timeout=timeout) as conn:
        response = result_in(conn, ticket)
        response["lifecycle"] = snapshot(conn, ticket.request_id)
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone()
        records = conn.execute(
            "SELECT seq,kind,text,truncated,source FROM messages WHERE request_id=? ORDER BY seq DESC LIMIT ?",
            (ticket.request_id, BUFFER_COUNT),
        ).fetchall()[::-1] if exists else []

    latest = records[-1][0] if records else 0
    if after > latest:
        raise Refusal("invalid_cursor")
    messages: list[Message] = []
    left, cursor = MAX_BYTES, after
    for seq, kind, text, truncated, source in records:
        if seq <= after:
            continue
        size = len(text.encode())
        if size > left:
            break
        messages.append(Message(sequence=seq, kind=kind, text=text, truncated=bool(truncated), source=source))
        left -= size
        cursor = seq
    if response["status"] == "running" and records and records[-1][1] in {"blocker", "needs_input"}:
        response["status"] = records[-1][1]
    return Snapshot(
        **response, messages=messages, cursor=f"{key}:{cursor}",
        gap=bool(records and after < records[0][0] - 1), has_more=cursor < latest,
    )


def wait(ticket: Wait, *, clock: Callable[[], float] = time.monotonic,
         pause: Callable[[float], None] = time.sleep) -> WaitResult:
    """Return on a terminal/attention state or at the deadline, with one page."""
    deadline = clock() + ticket.timeout_seconds
    target = workspace(ticket.workspace)
    key = _cursor_scope(ticket, target)
    while True:
        response = _page(ticket, target, key, max(0, min(2, deadline - clock())))
        remaining = deadline - clock()
        stopped = response["status"] in STOP
        if stopped or remaining <= 0:
            return WaitResult(**response, timed_out=not stopped)
        pause(min(0.05, remaining))

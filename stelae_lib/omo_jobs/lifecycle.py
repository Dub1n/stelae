"""Project independently recorded ticket milestones without inspecting reply text."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Literal, TypedDict

if TYPE_CHECKING:
    from .audit import AuditSnapshot


class Milestone(TypedDict):
    event: str
    at: str


class Lifecycle(TypedDict):
    dispatch: str
    assistant_reply: str
    events: list[Milestone]
    audit_tracking: Literal["untracked", "owner_reported"]
    audits: list[AuditSnapshot]


def handoff_in(conn: sqlite3.Connection, request_id: str) -> None:
    """Record Herdr's command acknowledgment, not worker start or completion."""
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_dispatch_handoffs (
        request_id TEXT PRIMARY KEY, acknowledged_at TEXT NOT NULL
    )""")
    conn.execute("""INSERT OR IGNORE INTO omo_dispatch_handoffs VALUES (
        ?, STRFTIME('%Y-%m-%d %H:%M:%f','now')
    )""", (request_id,))


def snapshot(conn: sqlite3.Connection, request_id: str) -> Lifecycle:
    from . import audit

    state, submitted, claimed, finished = conn.execute(
        "SELECT state,submitted_at,claimed_at,finished_at FROM jobs WHERE request_id=?",
        (request_id,),
    ).fetchone()
    events = [Milestone(event="ticket_queued", at=submitted)]
    dispatch = "queued"
    if claimed is not None:
        dispatch = "admitted"
        events.append(Milestone(event="dispatch_admitted", at=claimed))
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_dispatch_handoffs'"
    ).fetchone() is not None:
        row = conn.execute(
            "SELECT acknowledged_at FROM omo_dispatch_handoffs WHERE request_id=?", (request_id,),
        ).fetchone()
        if row is not None:
            dispatch = "handoff_acknowledged"
            events.append(Milestone(event="dispatch_handoff_acknowledged", at=row[0]))

    reply = "pending"
    match state:
        case "complete":
            reply = "recorded"
            events.append(Milestone(event="assistant_reply_recorded", at=finished))
        case "failed":
            reply = "failed"
            events.append(Milestone(event="assistant_reply_failed", at=finished))
        case "cleared":
            reply = "not_recorded"
            events.append(Milestone(event="ticket_cleared", at=finished))
        case "cancelled":
            dispatch, reply = "cancelled", "not_recorded"
            events.append(Milestone(event="ticket_cancelled", at=finished))
    audits = audit.snapshot(conn, request_id)["audits"]
    return Lifecycle(dispatch=dispatch, assistant_reply=reply,
                     events=sorted(events, key=lambda e: e["at"]),
                     audit_tracking="owner_reported" if audits else "untracked", audits=audits)

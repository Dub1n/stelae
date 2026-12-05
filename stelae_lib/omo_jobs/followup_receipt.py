"""Read the immutable result of one exact follow-up send."""

from __future__ import annotations

import sqlite3
from typing import NotRequired

from . import metadata, progress
from .mailbox import Refusal, Ticket, title_in


class FollowupReceipt(progress.WithProgress, metadata.WithMetadata):
    send_id: str
    status: str
    request_id: NotRequired[str]
    title: NotRequired[str]
    turn_id: NotRequired[int]
    output: NotRequired[str]
    truncated: NotRequired[bool]
    native_delivery_id: NotRequired[str]


def receipt(conn: sqlite3.Connection, ticket: Ticket, send_id: str, *, include_progress: bool = False) -> FollowupReceipt:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='omo_followup_sends' AND type='table'").fetchone()
    if exists is None:
        raise Refusal("followup_not_found")
    row = conn.execute("""SELECT sends.state, sends.turn_id, turns.output, turns.truncated, native.delivery_id
        FROM omo_followup_sends AS sends LEFT JOIN omo_followup_turns AS turns USING (launch_token, session_id, turn_id)
        LEFT JOIN omo_followup_native AS native USING (send_id)
        WHERE sends.request_id=? AND sends.send_id=?""", (ticket.request_id, send_id)).fetchone()
    if row is None:
        raise Refusal("followup_not_found")
    status, turn_id, output, truncated, native_id = row
    result = FollowupReceipt(send_id=send_id, status=status)
    if (title := title_in(conn, ticket.request_id)) is not None:
        result["title"] = title
        result["request_id"] = ticket.request_id
    if turn_id is not None:
        result["turn_id"] = turn_id
    if output is not None:
        result["output"] = output
    if truncated is not None:
        result["truncated"] = bool(truncated)
    if native_id is not None:
        result["native_delivery_id"] = native_id
    if include_progress and turn_id is not None and status in {"complete", "failed"}:
        result.update(progress.load(conn, ticket.request_id, turn_id))
    if status == "complete":
        result.update(metadata.load_followup(conn, ticket.request_id, send_id))
    return result

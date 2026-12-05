"""Private follow-up state; never update the original job or its delivery records."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Annotated, Literal, NotRequired, TypedDict
from uuid import uuid4

from pydantic import Field, StringConstraints, model_validator

from . import progress
from .herdr import Launch
from .mailbox import RESULT_BYTES, BriefText, Refusal, Ticket, title_in
from .wait import visible


class Followup(Ticket):
    message: BriefText
    mode: Literal["normal", "queue", "steer"] = "normal"
    expected_turn: Annotated[int, Field(ge=0, le=2**53 - 1)] | None = None
    retry_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")] | None = None

    @model_validator(mode="after")
    def expected_turn_matches_mode(self) -> Followup:
        if (self.mode == "steer") != (self.expected_turn is not None):
            raise ValueError("expected_turn is required for steer and disallowed otherwise")
        return self


class FollowupReceipt(progress.WithProgress):
    send_id: str
    status: str
    request_id: NotRequired[str]
    title: NotRequired[str]
    turn_id: NotRequired[int]
    output: NotRequired[str]
    truncated: NotRequired[bool]
    native_delivery_id: NotRequired[str]


def _schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_followup_sends (
        send_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, launch_token TEXT NOT NULL,
        session_id TEXT NOT NULL, retry_key TEXT, fingerprint TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'reserved', turn_id INTEGER,
        UNIQUE(request_id, retry_key)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_followup_turns (
        launch_token TEXT NOT NULL, session_id TEXT NOT NULL, turn_id INTEGER NOT NULL,
        state TEXT NOT NULL, output TEXT, truncated INTEGER NOT NULL,
        PRIMARY KEY(launch_token, session_id, turn_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_followup_native (
        send_id TEXT PRIMARY KEY, delivery_id TEXT UNIQUE
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_followup_notices (
        notice_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, launch_token TEXT NOT NULL,
        session_id TEXT NOT NULL, turn_id INTEGER NOT NULL,
        finished_at TEXT NOT NULL DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f','now')),
        UNIQUE(launch_token, session_id, turn_id)
    )""")


def notice_id(launch: Launch, turn_id: int) -> str:
    return "followup-" + hashlib.sha256(f"{launch.token}\0{launch.session_id}\0{turn_id}".encode()).hexdigest()[:32]


def record_admission(conn: sqlite3.Connection, send_id: str, admission: dict[str, str]) -> None:
    conn.execute("INSERT INTO omo_followup_native VALUES (?,?)", (send_id, admission["native_delivery_id"]))
    conn.execute("UPDATE omo_followup_sends SET state=? WHERE send_id=? AND state='reserved'",
                 (admission["status"], send_id))


def settle_native(conn: sqlite3.Connection, ticket: Ticket, launch: Launch, delivery_id: str,
                  turn_id: int, text: str, *, failed: bool, clipped: bool,
                  progress_tail: progress.Capture | None = None) -> tuple[bool, bool]:
    """Return whether the receipt matched and whether a new turn was committed."""
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='omo_followup_native' AND type='table'",
    ).fetchone()
    if present is None:
        return False, False
    row = conn.execute("""SELECT sends.send_id, sends.state, sends.turn_id
        FROM omo_followup_sends AS sends JOIN omo_followup_native AS native USING (send_id)
        WHERE sends.request_id=? AND sends.launch_token=? AND sends.session_id=? AND native.delivery_id=?""",
        (ticket.request_id, launch.token, launch.session_id, delivery_id)).fetchone()
    if row is None:
        return False, False
    send_id, state, previous_turn = row
    if state in {"complete", "failed"}:
        return previous_turn == turn_id, False
    existing = conn.execute("""SELECT state FROM omo_followup_turns
        WHERE launch_token=? AND session_id=? AND turn_id=?""",
        (launch.token, launch.session_id, turn_id)).fetchone()
    if existing is not None:
        conn.execute("""UPDATE omo_followup_sends SET state=?, turn_id=?
            WHERE send_id=? AND state IN ('queued', 'admitted')""", (existing[0], turn_id, send_id))
        return True, False
    committed = applied(conn, ticket, launch, send_id, turn_id) and settle(
        conn, ticket, launch, turn_id, text, failed=failed, clipped=clipped, progress_tail=progress_tail,
    )
    return committed, committed


def reserve(conn: sqlite3.Connection, request: Followup, launch: Launch) -> tuple[str, str, bool]:
    """Reserve against the exact launch; a retry must not retarget a replacement."""
    _schema(conn)
    prior = retry_receipt(conn, request)
    if prior is not None:
        return prior["send_id"], prior["status"], True
    fingerprint = _fingerprint(request)
    if launch.state not in {"started", "complete", "failed"} or not launch.pane_id or not launch.session_id:
        raise Refusal("followup_session_unavailable")
    if launch.initial_turn is None:
        raise Refusal("followup_session_unavailable")
    send_id = uuid4().hex
    conn.execute("""INSERT INTO omo_followup_sends
        (send_id, request_id, launch_token, session_id, retry_key, fingerprint)
        VALUES (?,?,?,?,?,?)""",
        (send_id, request.request_id, launch.token, launch.session_id, request.retry_key, fingerprint))
    return send_id, "reserved", False


def _fingerprint(request: Followup) -> str:
    return hashlib.sha256(json.dumps(
        [request.workspace, request.mode, request.expected_turn, request.message],
        ensure_ascii=True, separators=(",", ":"),
    ).encode()).hexdigest()


def retry_receipt(conn: sqlite3.Connection, request: Followup) -> FollowupReceipt | None:
    if request.retry_key is None or conn.execute("""SELECT 1 FROM sqlite_master
            WHERE name='omo_followup_sends' AND type='table'""").fetchone() is None:
        return None
    row = conn.execute("""SELECT send_id, fingerprint FROM omo_followup_sends
        WHERE request_id=? AND retry_key=?""", (request.request_id, request.retry_key)).fetchone()
    if row is None:
        return None
    if row[1] != _fingerprint(request):
        raise Refusal("followup_retry_conflict")
    return receipt(conn, request, row[0])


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
    return result


def applied(conn: sqlite3.Connection, ticket: Ticket, launch: Launch, send_id: str, turn_id: int) -> bool:
    """Bind only on a receiver-confirmed application, not on transport admission."""
    if (launch.state not in {"started", "complete", "failed"} or launch.initial_turn is None
            or turn_id < launch.initial_turn or (launch.state != "started" and turn_id == launch.initial_turn)):
        return False
    _schema(conn)
    identity = (send_id, ticket.request_id, launch.token, launch.session_id)
    changed = conn.execute("""UPDATE omo_followup_sends SET state='applied', turn_id=?
        WHERE send_id=? AND request_id=? AND launch_token=? AND session_id=?
        AND state IN ('reserved', 'claimed', 'queued', 'admitted')
        AND NOT EXISTS (SELECT 1 FROM omo_followup_turns WHERE launch_token=? AND session_id=? AND turn_id=?)""",
        (turn_id, *identity, launch.token, launch.session_id, turn_id)).rowcount
    return changed == 1 or conn.execute("""SELECT 1 FROM omo_followup_sends
        WHERE send_id=? AND request_id=? AND launch_token=? AND session_id=? AND turn_id=? AND state='applied'""",
        (*identity, turn_id)).fetchone() is not None


def settle(conn: sqlite3.Connection, ticket: Ticket, launch: Launch, turn_id: int, text: str,
           *, failed: bool = False, clipped: bool = False, progress_tail: progress.Capture | None = None) -> bool:
    """Commit one result per observed turn, even if it applied several sends."""
    _schema(conn)
    identity = (launch.token, launch.session_id, turn_id)
    output, truncated = visible(text, RESULT_BYTES)
    state = "failed" if failed or not output.strip() else "complete"
    updated = conn.execute("""UPDATE omo_followup_sends SET state=?
        WHERE launch_token=? AND session_id=? AND turn_id=? AND request_id=? AND state='applied'""",
        (state, *identity, ticket.request_id)).rowcount
    if not updated:
        return False
    conn.execute("INSERT INTO omo_followup_turns VALUES (?,?,?,?,?,?)",
                 (*identity, state, output.strip() if state == "complete" else None, truncated or clipped))
    progress.save(conn, ticket.request_id, turn_id, progress_tail)
    conn.execute("""INSERT INTO omo_followup_notices
        (notice_id, request_id, launch_token, session_id, turn_id) VALUES (?,?,?,?,?)""",
        (notice_id(launch, turn_id), ticket.request_id, *identity))
    return True


def stage_boundary(conn: sqlite3.Connection, request: Followup, launch: Launch) -> tuple[str, str, bool]:
    """Stage normal input without dispatching it to either native lane."""
    if request.mode != "normal":
        raise Refusal("invalid_followup_mode")
    return _stage(conn, request, launch)


def stage_control(conn: sqlite3.Connection, request: Followup, launch: Launch) -> tuple[str, str, bool]:
    if request.mode == "normal":
        raise Refusal("invalid_followup_mode")
    return _stage(conn, request, launch)


def retire_uncertain(conn: sqlite3.Connection, launch: Launch) -> None:
    """Do not replay pending or partly applied sends from a closed worker."""
    conn.execute("""UPDATE omo_followup_sends SET state='not_confirmed'
        WHERE launch_token=? AND session_id=?
        AND state IN ('reserved','pending_boundary','pending_control','claimed','applied','queued','admitted')""",
        (launch.token, launch.session_id))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='omo_followup_boundary' AND type='table'").fetchone():
        conn.execute("""DELETE FROM omo_followup_boundary WHERE send_id IN (
            SELECT send_id FROM omo_followup_sends WHERE launch_token=? AND session_id=? AND state='not_confirmed'
        )""", (launch.token, launch.session_id))


def stage_reopen(conn: sqlite3.Connection, request: Followup, launch: Launch) -> tuple[str, str, bool]:
    _schema(conn)
    retire_uncertain(conn, launch)
    return _stage(conn, request, launch)


def last_turn(conn: sqlite3.Connection, launch: Launch) -> int:
    row = conn.execute("SELECT max(turn_id) FROM omo_followup_sends WHERE launch_token=? AND session_id=?",
                       (launch.token, launch.session_id)).fetchone()
    return max(launch.initial_turn or 0, row[0] or 0)


def _stage(conn: sqlite3.Connection, request: Followup, launch: Launch) -> tuple[str, str, bool]:
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_followup_boundary (
        send_id TEXT PRIMARY KEY, message TEXT NOT NULL, expires INTEGER NOT NULL,
        mode TEXT NOT NULL, expected_turn INTEGER
    )""")
    _schema(conn)
    _expire_boundary(conn)
    send_id, state, duplicate = reserve(conn, request, launch)
    if duplicate:
        return send_id, state, True
    count = conn.execute("""SELECT COUNT(*) FROM omo_followup_sends
        WHERE request_id=? AND launch_token=? AND state IN ('pending_boundary', 'pending_control', 'claimed')""",
        (request.request_id, launch.token)).fetchone()[0]
    if count >= 16:
        raise Refusal("followup_backlog_full")
    conn.execute("INSERT INTO omo_followup_boundary VALUES (?, ?, unixepoch() + ?, ?, ?)",
                 (send_id, request.message, 5 if request.mode == "steer" else 300,
                  request.mode, request.expected_turn))
    state = "pending_boundary" if request.mode == "normal" else "pending_control"
    conn.execute("UPDATE omo_followup_sends SET state=? WHERE send_id=?", (state, send_id))
    return send_id, state, False


def _expire_boundary(conn: sqlite3.Connection) -> None:
    conn.execute("""UPDATE omo_followup_sends SET state='expired' WHERE state IN ('pending_boundary', 'pending_control')
        AND send_id IN (SELECT send_id FROM omo_followup_boundary WHERE expires <= unixepoch())""")
    conn.execute("DELETE FROM omo_followup_boundary WHERE expires <= unixepoch()")


def claim_boundary(conn: sqlite3.Connection, ticket: Ticket, launch: Launch, *,
                   control: bool = False) -> dict[str, object] | None:
    """Only an authenticated worker at a boundary may take a pending input."""
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='omo_followup_boundary' AND type='table'",
    ).fetchone()
    if present is None:
        return None
    _expire_boundary(conn)
    row = conn.execute("""SELECT sends.send_id, pending.message, pending.mode, pending.expected_turn
        FROM omo_followup_sends AS sends JOIN omo_followup_boundary AS pending USING (send_id)
        WHERE request_id=? AND launch_token=? AND session_id=? AND state=?
        ORDER BY pending.rowid LIMIT 1""", (ticket.request_id, launch.token, launch.session_id,
                                            "pending_control" if control else "pending_boundary")).fetchone()
    if row is None:
        return None
    send_id, message, mode, expected = row
    conn.execute("UPDATE omo_followup_sends SET state='claimed' WHERE send_id=?", (send_id,))
    conn.execute("DELETE FROM omo_followup_boundary WHERE send_id=?", (send_id,))
    if control:
        conn.execute("INSERT INTO omo_followup_native VALUES(?,?)", (send_id, send_id))
        return {"send_id": send_id, "message": message, "mode": mode, "expected_turn": expected}
    return {"send_id": send_id, "message": message}


def control_outcome(conn: sqlite3.Connection, ticket: Ticket, launch: Launch, send_id: str, status: str) -> bool:
    return conn.execute("""UPDATE omo_followup_sends SET state=?
        WHERE send_id=? AND request_id=? AND launch_token=? AND session_id=? AND state='claimed'
        AND EXISTS (SELECT 1 FROM omo_followup_native WHERE send_id=? AND delivery_id=?)""",
        (status, send_id, ticket.request_id, launch.token, launch.session_id, send_id, send_id)).rowcount == 1

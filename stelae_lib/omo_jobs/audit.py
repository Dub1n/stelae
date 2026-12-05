"""Explicit, bounded audit receipt recording in a ticket's SQLite mailbox.

The authenticated local caller declares an audit ID and category, records
monotonic enum-only progress, and optionally seals one immutable outcome.
This module records declarations only; it never executes an audit.

Public API:
    report(conn, typed_report) -> bool | None | FinalReceipt
    snapshot(conn, request_id) -> AuditCollection
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Final, Literal, NotRequired, TypedDict

from pydantic import Field, StringConstraints

from .mailbox import Refusal, Ticket

AuditId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")]
AuditKind = Literal["compliance", "privacy", "reliability", "security", "verification"]
ProgressPhase = Literal["queued", "running", "reviewing"]
Outcome = Literal["blocked", "failed", "passed"]
MAX_SEQUENCE = 2**53 - 1
MAX_AUDITS_PER_TICKET: Final = 8
MAX_PROGRESS_PER_AUDIT: Final = 32


class Declaration(Ticket):
    action: Literal["declare"] = "declare"
    audit_id: AuditId
    kind: AuditKind


class ProgressReport(Ticket):
    action: Literal["progress"] = "progress"
    audit_id: AuditId
    sequence: Annotated[int, Field(gt=0, le=MAX_SEQUENCE)]
    phase: ProgressPhase


class FinalizationReport(Ticket):
    action: Literal["finalize"] = "finalize"
    audit_id: AuditId
    outcome: Outcome


AuditReport = Annotated[Declaration | ProgressReport | FinalizationReport, Field(discriminator="action")]


class ProgressEvent(TypedDict):
    sequence: int
    phase: ProgressPhase


class FinalReceipt(TypedDict):
    audit_id: str
    outcome: Outcome
    final_sequence: int


class AuditSnapshot(TypedDict):
    audit_id: str
    kind: AuditKind
    progress: list[ProgressEvent]
    receipt: NotRequired[FinalReceipt]


class AuditCollection(TypedDict):
    request_id: str
    audits: list[AuditSnapshot]


def _schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_audit_declarations (
        audit_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, request_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('compliance','privacy','reliability','security','verification')),
        UNIQUE(workspace, request_id, audit_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_audit_progress (
        audit_id TEXT NOT NULL REFERENCES omo_audit_declarations(audit_id),
        sequence INTEGER NOT NULL CHECK(sequence > 0 AND sequence <= 9007199254740991),
        phase TEXT NOT NULL CHECK(phase IN ('queued','running','reviewing')),
        PRIMARY KEY(audit_id, sequence)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_audit_receipts (
        audit_id TEXT PRIMARY KEY REFERENCES omo_audit_declarations(audit_id),
        outcome TEXT NOT NULL CHECK(outcome IN ('blocked','failed','passed')),
        final_sequence INTEGER NOT NULL CHECK(final_sequence >= 0 AND final_sequence <= 9007199254740991)
    )""")


def declare(conn: sqlite3.Connection, declaration: Declaration) -> bool:
    """Store the explicit audit declaration; return False for an exact retry."""
    _schema(conn)
    existing = conn.execute(
        "SELECT workspace, request_id, kind FROM omo_audit_declarations WHERE audit_id=?",
        (declaration.audit_id,),
    ).fetchone()
    identity = (declaration.workspace, declaration.request_id, declaration.kind)
    if existing is not None:
        if existing != identity:
            raise Refusal("audit_declaration_conflict")
        return False
    count = conn.execute(
        "SELECT count(*) FROM omo_audit_declarations WHERE request_id=?", (declaration.request_id,),
    ).fetchone()[0]
    if count >= MAX_AUDITS_PER_TICKET:
        raise Refusal("audit_limit")
    conn.execute(
        "INSERT INTO omo_audit_declarations(audit_id, workspace, request_id, kind) VALUES (?,?,?,?)",
        (declaration.audit_id, *identity),
    )
    return True


def _require_declaration(conn: sqlite3.Connection, ticket: Ticket, audit_id: str) -> tuple[str, str]:
    row = conn.execute(
        "SELECT workspace, kind FROM omo_audit_declarations WHERE audit_id=? AND request_id=?",
        (audit_id, ticket.request_id),
    ).fetchone()
    if row is None or row[0] != ticket.workspace:
        raise Refusal("audit_not_found")
    return row


def _record_progress(
    conn: sqlite3.Connection, ticket: Ticket, audit_id: AuditId, sequence: int, phase: ProgressPhase,
) -> None:
    """Append one bounded progress event with a strictly increasing sequence."""
    if isinstance(sequence, bool) or not 1 <= sequence <= MAX_SEQUENCE:
        raise Refusal("audit_invalid_sequence")
    if phase not in {"queued", "running", "reviewing"}:
        raise Refusal("audit_invalid_phase")
    _schema(conn)
    _require_declaration(conn, ticket, audit_id)
    if conn.execute("SELECT 1 FROM omo_audit_receipts WHERE audit_id=?", (audit_id,)).fetchone():
        raise Refusal("audit_already_finalized")
    prior, count = conn.execute(
        "SELECT max(sequence), count(*) FROM omo_audit_progress WHERE audit_id=?", (audit_id,),
    ).fetchone()
    if prior is not None and sequence <= prior:
        raise Refusal("audit_sequence_conflict")
    if count >= MAX_PROGRESS_PER_AUDIT:
        raise Refusal("audit_progress_limit")
    conn.execute(
        "INSERT INTO omo_audit_progress(audit_id, sequence, phase) VALUES (?,?,?)",
        (audit_id, sequence, phase),
    )


def _finalize(
    conn: sqlite3.Connection, ticket: Ticket, audit_id: AuditId, outcome: Outcome,
) -> FinalReceipt:
    """Seal one final receipt; an identical retry returns the original receipt."""
    if outcome not in {"blocked", "failed", "passed"}:
        raise Refusal("audit_invalid_outcome")
    _schema(conn)
    _require_declaration(conn, ticket, audit_id)
    final_sequence = conn.execute(
        "SELECT coalesce(max(sequence), 0) FROM omo_audit_progress WHERE audit_id=?", (audit_id,),
    ).fetchone()[0]
    prior = conn.execute(
        "SELECT outcome, final_sequence FROM omo_audit_receipts WHERE audit_id=?", (audit_id,),
    ).fetchone()
    if prior is not None:
        if prior != (outcome, final_sequence):
            raise Refusal("audit_receipt_immutable")
        return FinalReceipt(audit_id=audit_id, outcome=prior[0], final_sequence=prior[1])
    conn.execute(
        "INSERT INTO omo_audit_receipts(audit_id, outcome, final_sequence) VALUES (?,?,?)",
        (audit_id, outcome, final_sequence),
    )
    return FinalReceipt(audit_id=audit_id, outcome=outcome, final_sequence=final_sequence)


def report(conn: sqlite3.Connection, request: AuditReport) -> bool | None | FinalReceipt:
    """Record one typed declaration, progress update, or immutable final receipt."""
    if isinstance(request, Declaration):
        return declare(conn, request)
    if isinstance(request, ProgressReport):
        _record_progress(conn, request, request.audit_id, request.sequence, request.phase)
        return None
    return _finalize(conn, request, request.audit_id, request.outcome)


def snapshot(conn: sqlite3.Connection, request_id: str) -> AuditCollection:
    """Read all declared audits for this mailbox request in stable order."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_audit_declarations'",
    ).fetchone()
    if exists is None:
        return AuditCollection(request_id=request_id, audits=[])
    audits: list[AuditSnapshot] = []
    for audit_id, kind in conn.execute(
        "SELECT audit_id, kind FROM omo_audit_declarations WHERE request_id=? ORDER BY audit_id",
        (request_id,),
    ):
        progress = [
            ProgressEvent(sequence=row[0], phase=row[1])
            for row in conn.execute(
                "SELECT sequence, phase FROM omo_audit_progress WHERE audit_id=? ORDER BY sequence",
                (audit_id,),
            )
        ]
        item = AuditSnapshot(audit_id=audit_id, kind=kind, progress=progress)
        receipt = conn.execute(
            "SELECT outcome, final_sequence FROM omo_audit_receipts WHERE audit_id=?", (audit_id,),
        ).fetchone()
        if receipt is not None:
            item["receipt"] = FinalReceipt(audit_id=audit_id, outcome=receipt[0], final_sequence=receipt[1])
        audits.append(item)
    return AuditCollection(request_id=request_id, audits=audits)

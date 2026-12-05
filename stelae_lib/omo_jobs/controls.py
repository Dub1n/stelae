"""Exact-ticket controls; never signal a process or manipulate a pane."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from .dispatch_policy import load_dispatch_policy
from .mailbox import Refusal, Ticket, mailbox, workspace

Control = Literal["cancel-queued", "interrupt-assistant"]


class Receipt(TypedDict):
    request_id: str
    status: str
    admitted: bool
    completed: bool
    duplicate: bool
    error: NotRequired[str]


def control(ticket: Ticket, operation: Control, *, via_stdio: bool) -> Receipt:
    """Serialize queued cancellation against the same transaction used for claims."""
    if via_stdio:
        policy = load_dispatch_policy()
        if policy is None or not policy.allow_local_ticket_controls:
            raise Refusal("local_ticket_controls_disabled")
    cancelling = operation == "cancel-queued"
    with mailbox(workspace(ticket.workspace), read_only=not cancelling) as conn:
        row = conn.execute("SELECT state FROM jobs WHERE request_id=?", (ticket.request_id,)).fetchone()
        if row is None:
            raise Refusal("unknown_request")
        status = row[0]
        receipt = Receipt(request_id=ticket.request_id, status=status, admitted=False,
                          completed=False, duplicate=False)
        if not cancelling:
            receipt["error"] = ("verified_native_interrupt_unavailable" if status in {"running", "complete"}
                                else "no_interruptible_assistant")
            return receipt
        if status == "cancelled":
            return Receipt(request_id=ticket.request_id, status="cancelled", admitted=True,
                           completed=True, duplicate=True)
        if status != "queued":
            receipt["error"] = "not_queued"
            return receipt
        conn.execute("""
            UPDATE jobs SET state='cancelled',
                finished_at=STRFTIME('%Y-%m-%d %H:%M:%f','now')
            WHERE request_id=? AND state='queued'
        """, (ticket.request_id,))
        return Receipt(request_id=ticket.request_id, status="cancelled", admitted=True,
                       completed=True, duplicate=False)

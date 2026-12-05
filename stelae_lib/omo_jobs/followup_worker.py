"""Launch-authenticated worker protocol; private, not an MCP command tool."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Annotated, BinaryIO, Literal

from pydantic import Field, StringConstraints, model_validator

from . import followup_ledger as ledger
from . import followup_presence as presence
from . import herdr, progress
from .completion import _target
from .directories import directory_scope
from .mailbox import Empty, Refusal, Ticket, mailbox
from .metadata import OptionalCapture
from .retained_session import retained_in

Identity = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Turn = Annotated[int, Field(ge=0, le=2**53 - 1)]


class WorkerEvent(Empty):
    action: Literal["ready", "shutdown", "claim_boundary", "claim_control", "control_outcome",
                    "applied", "settled", "native_settled"]
    token: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{48}$")]
    pane_id: Identity
    session_id: Identity
    send_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None
    delivery_id: Identity | None = None
    turn_id: Turn | None = None
    text: Annotated[str, StringConstraints(max_length=8192)] = ""
    failed: bool = False
    clipped: bool = False
    progress_tail: progress.Capture | None = None
    metadata: OptionalCapture = None
    worker_pid: Annotated[int, Field(gt=1, le=2**31 - 1)] | None = None
    cwd: Annotated[str, StringConstraints(min_length=1, max_length=4096)] | None = None
    agent_dir: Annotated[str, StringConstraints(min_length=1, max_length=4096)] | None = None
    status: Literal["queued", "admitted", "turn_conflict", "not_steerable", "held_draft", "not_confirmed"] | None = None

    @model_validator(mode="after")
    def action_fields(self) -> WorkerEvent:
        if ((self.action != "settled"
             and (self.send_id is not None) != (self.action in {"applied", "control_outcome"}))
                or (self.status is not None) != (self.action == "control_outcome")
                or (self.delivery_id is not None) != (self.action == "native_settled")
                or (self.turn_id is not None) != (self.action in {"applied", "settled", "native_settled"})
                or any((value is not None) != (self.action == "ready")
                       for value in (self.worker_pid, self.cwd, self.agent_dir))
                or (self.action not in {"settled", "native_settled"}
                    and (self.text or self.failed or self.clipped or self.progress_tail is not None
                         or self.metadata is not None))):
            raise ValueError("fields do not match worker action")
        return self


def handle(ticket: Ticket, stdin: BinaryIO) -> dict[str, object]:
    payload = stdin.read(65_537)
    if not payload or len(payload) > 65_536:
        raise Refusal("invalid_followup_worker_event")
    event = WorkerEvent.model_validate_json(payload)
    target = _target(ticket.workspace)
    with herdr.locked(target), mailbox(target) as conn:
        launch = herdr.read_launch(conn, ticket)
        if (launch.state not in {"started", "complete", "failed"} or launch.initial_turn is None
                or not secrets.compare_digest(launch.token, event.token)
                or (launch.pane_id, launch.session_id) != (event.pane_id, event.session_id)):
            raise Refusal("followup_native_identity_mismatch")
        if event.action == "ready" and event.worker_pid and event.cwd and event.agent_dir:
            retained = retained_in(conn, ticket, launch) if launch.payload is None else None
            approved_cwd = None
            if retained is not None and retained.scope == directory_scope(Path(event.cwd)):
                approved_cwd = retained.scope["cwd"]
            return {"ready": presence.register(conn, launch, pid=event.worker_pid,
                                                cwd=event.cwd, agent_dir=event.agent_dir,
                                                approved_cwd=approved_cwd)}
        if event.action == "shutdown":
            presence.revoke(conn, launch)
            return {"closed": True}
        if event.action in {"claim_boundary", "claim_control"}:
            return {"pending": ledger.claim_boundary(conn, ticket, launch, control=event.action == "claim_control")}
        if event.action == "control_outcome" and event.send_id and event.status:
            return {"updated": ledger.control_outcome(conn, ticket, launch, event.send_id, event.status)}
        if event.turn_id is None:
            raise Refusal("invalid_followup_worker_event")
        if event.action == "applied" and event.send_id is not None:
            return {"applied": ledger.applied(conn, ticket, launch, event.send_id, event.turn_id)}
        notice = ledger.notice_id(launch, event.turn_id)
        if event.action == "native_settled" and event.delivery_id is not None:
            committed, new_notice = ledger.settle_native(conn, ticket, launch, event.delivery_id, event.turn_id,
                                                         event.text, failed=event.failed, clipped=event.clipped,
                                                         progress_tail=event.progress_tail,
                                                         execution_metadata=event.metadata)
        else:
            evidence = (ledger.SendEvidence(event.send_id, event.metadata)
                        if event.send_id is not None and event.metadata is not None else None)
            committed = ledger.settle(conn, ticket, launch, event.turn_id, event.text,
                                      failed=event.failed, clipped=event.clipped, progress_tail=event.progress_tail,
                                      evidence=evidence)
            new_notice = committed
    if new_notice:
        schedule_notice(ticket, target, notice)
    return {"settled": committed}


def schedule_notice(ticket: Ticket, target: Path, notice: str) -> None:
    from . import notification

    with mailbox(target, read_only=True) as conn:
        if herdr.is_local_origin(conn, ticket):
            return
        launch = herdr.read_launch(conn, ticket)
    enabled = notification.enabled()
    if not enabled and (not launch.slack_file or not launch.slack_channel):
        return
    notification.schedule(ticket, target, "deliver-followup", notice, events_enabled=enabled)

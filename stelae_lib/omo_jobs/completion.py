"""Correlate job-scoped native events and commit at most one terminal result."""

from __future__ import annotations

import re
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, BinaryIO, Final, Literal, NotRequired, TypedDict, assert_never

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from . import herdr, metadata, progress, slack
from .directories import is_alias, state_root
from .launch_proof import record_workspace
from .mailbox import RESULT_BYTES, Refusal, Ticket, mailbox, private_dir
from .metadata import OptionalCapture
from .wait import publish, visible

_EVENT_BYTES: Final = 65_536
_IDENTITY = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class NativeEvent(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    phase: Literal["bind", "progress", "settled", "rejected"]
    token: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{48}$")]
    pane_id: _IDENTITY
    session_id: _IDENTITY
    input_id: _IDENTITY | None = None
    initial_turn: Annotated[int, Field(ge=0, le=2**31 - 1)] | None = None
    text: Annotated[str, StringConstraints(max_length=8192)] = ""
    failed: bool = False
    clipped: bool = False
    progress_tail: progress.Capture | None = None
    metadata: OptionalCapture = None


class EventResult(TypedDict):
    emitted: bool
    relay: NotRequired[str]


@dataclass(frozen=True, slots=True)
class Transition:
    emitted: bool
    terminal: slack.Terminal | None = None


def _target(raw: str) -> Path:
    target = Path(raw)
    root = state_root()
    if (not target.is_absolute() or target.parent.parent != root
            or not ((target.parent.name == "omo-local" and is_alias(target.name))
                    or (target.parent.name == "omo-directories"
                        and re.fullmatch(r"[a-f0-9]{64}", target.name)))):
        raise Refusal("invalid_native_target")
    private_dir(target.parent)
    return private_dir(target)


def commit_event(ticket: Ticket, stdin: BinaryIO) -> EventResult:
    raw = stdin.read(_EVENT_BYTES + 1)
    if not raw or len(raw) > _EVENT_BYTES:
        raise Refusal("invalid_native_event")
    try:
        event = NativeEvent.model_validate_json(raw)
    except ValidationError:
        raise Refusal("invalid_native_event") from None
    target = _target(ticket.workspace)
    with herdr.locked(target):
        with mailbox(target) as conn:
            outcome = _transition(conn, ticket, target, event)
        if event.phase == "progress" and outcome.emitted:
            publish(ticket, "message", event.text, target=target)
    if outcome.terminal is None:
        return {"emitted": outcome.emitted}
    from .notification import notify

    return {"emitted": True, "relay": notify(ticket, target)}


def _transition(conn: sqlite3.Connection, ticket: Ticket, target: Path, event: NativeEvent) -> Transition:
    if (event.progress_tail is not None or event.metadata is not None) and event.phase != "settled":
        raise Refusal("invalid_native_event")
    row = herdr.read_launch(conn, ticket)
    if not (secrets.compare_digest(row.token, event.token) and event.pane_id == row.pane_id):
        raise Refusal("native_identity_mismatch")
    identity = (event.session_id, event.input_id, event.initial_turn)
    bound = (row.session_id, row.input_id, row.initial_turn)
    if (row.state in {"complete", "failed"} and identity == bound
            and (event.initial_turn is None) == (event.phase == "rejected")
            and event.phase in {"settled", "rejected"}):
        return Transition(False)
    if row.state != "started" or row.payload is None:
        raise Refusal("native_identity_mismatch")
    match event.phase:
        case "bind":
            if event.initial_turn is None or (row.session_id is not None and identity != bound):
                raise Refusal("native_identity_mismatch")
            if row.session_id is not None:
                return Transition(False)
            conn.execute("UPDATE omo_launches SET session_id=?,input_id=?,initial_turn=? WHERE request_id=?",
                         (*identity, ticket.request_id))
            return Transition(True)
        case "progress" | "settled":
            if event.initial_turn is None or identity != bound:
                raise Refusal("native_identity_mismatch")
            if event.phase == "progress":
                return Transition(True)
        case "rejected":
            if row.session_id is not None or event.initial_turn is not None or not event.input_id or not event.failed:
                raise Refusal("invalid_native_event")
        case unreachable:
            assert_never(unreachable)
    status = _settle(conn, ticket, event)
    progress.save(conn, ticket.request_id, progress.ORIGINAL, event.progress_tail)
    if status == "complete":
        metadata.save(conn, ticket.request_id, event.metadata)
    record_workspace(conn, ticket, target, row.payload["cwd"])
    return Transition(True, status)


def _settle(conn: sqlite3.Connection, ticket: Ticket, event: NativeEvent) -> slack.Terminal:
    text, clipped = visible(event.text, RESULT_BYTES)
    state: slack.Terminal = "failed" if event.failed or not text.strip() else "complete"
    changed = conn.execute(
        """UPDATE jobs SET state=?,output=?,truncated=?,finished_at=STRFTIME('%Y-%m-%d %H:%M:%f','now')
        WHERE request_id=? AND state='running'""",
        (state, text.strip() if state == "complete" else None, clipped or event.clipped, ticket.request_id),
    ).rowcount
    if changed != 1:
        raise Refusal("not_running")
    conn.execute(
        """UPDATE omo_launches SET state=?,session_id=?,input_id=?,initial_turn=?,payload=NULL
        WHERE request_id=?""",
        (state, event.session_id, event.input_id, event.initial_turn, ticket.request_id),
    )
    return state

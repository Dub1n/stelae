"""Load a separately committed follow-up notice and deliver its status once."""

from __future__ import annotations

import re
from pathlib import Path

from . import events, herdr, notification, progress, slack, webhook
from .completion import _target
from .launch_proof import _workspace_for
from .mailbox import Refusal, Ticket, mailbox


def deliver(ticket: Ticket, notice_id: str) -> dict[str, str | int]:
    if re.fullmatch(r"followup-[a-f0-9]{32}", notice_id) is None:
        raise Refusal("followup_notice_not_found")
    target = _target(ticket.workspace)
    with mailbox(target, read_only=True) as conn:
        if herdr.is_local_origin(conn, ticket):
            return {"event_attempts": 0, "relay": "local_completion_available"}
        launch = herdr.read_launch(conn, ticket)
        row = conn.execute("""SELECT finished_at, turn_id, state, output, truncated
            FROM omo_followup_notices JOIN omo_followup_turns USING (launch_token, session_id, turn_id)
            WHERE notice_id=? AND request_id=? AND launch_token=? AND session_id=?""",
            (notice_id, ticket.request_id, launch.token, launch.session_id)).fetchone()
        if row is None:
            raise Refusal("followup_notice_not_found")
        finished, turn_id, state, output, truncated = row
        tail = progress.load(conn, ticket.request_id, turn_id)
        send_ids = [send[0] for send in conn.execute("""SELECT send_id FROM omo_followup_sends
            WHERE request_id=? AND launch_token=? AND session_id=? AND turn_id=? AND state=?
            ORDER BY rowid""", (ticket.request_id, launch.token, launch.session_id, turn_id, state))]
        selection = _workspace_for(conn, ticket)
        if selection is None and launch.payload is not None:
            cwd = launch.payload["cwd"]
            selection = target.name if target.parent.name == "omo-local" and cwd == str(target / "workspace") else cwd
    if state not in {"complete", "failed"} or not send_ids:
        raise Refusal("followup_notice_not_found")
    recipient = slack.destination(Path(launch.slack_file) if launch.slack_file else None, launch.slack_channel)
    if not notification.enabled():
        return {"event_attempts": 0, "relay": slack.notify(slack.Delivery(ticket, target, state, notice_id), recipient)}
    data = events.CompletionData(request_id=ticket.request_id, state=state,
                                 followup_id=notice_id, turn_id=turn_id, send_ids=send_ids)
    data.update(tail)
    if selection is not None:
        data["workspace"] = selection
    if output is not None:
        data["reply"] = output[:events.INLINE_REPLY_CHARACTERS]
        data["reply_truncated"] = bool(truncated or len(output) > events.INLINE_REPLY_CHARACTERS)
    try:
        attempts = events._post_claim(data, events._scope(target), finished, events._timestamp(finished))
    except (FileNotFoundError, webhook.CallbackError):
        attempts = events.DeliveryBatch(empty="no_subscription")
    return notification.finish_delivery(ticket, target, state, recipient, attempts, notice_id)

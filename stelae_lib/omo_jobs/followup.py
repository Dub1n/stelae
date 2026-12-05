"""Owner-authorized follow-up submission and exact receipt lookup."""

from __future__ import annotations

from pathlib import Path
from subprocess import TimeoutExpired
from typing import Annotated

from pydantic import StringConstraints

from . import followup_ledger as ledger
from . import followup_presence as presence
from . import herdr
from .dispatch_policy import load_dispatch_policy
from .followup_route import send_native, target_for, verify_native, verify_pane
from .mailbox import Refusal, Ticket, mailbox, title_in, workspace


class FollowupResult(Ticket):
    send_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    include_progress: bool = False


def result(request: FollowupResult) -> ledger.FollowupReceipt:
    try:
        with mailbox(workspace(request.workspace), read_only=True) as conn:
            return ledger.receipt(conn, request, request.send_id, include_progress=request.include_progress)
    except (FileNotFoundError, Refusal):
        raise Refusal("followup_not_found") from None


def send(request: ledger.Followup) -> dict[str, object]:
    policy = load_dispatch_policy()
    if policy is None:
        raise Refusal("followup_owner_dispatch_required")
    if request.retry_key is not None:
        prior = _retry(request)
        if prior is not None:
            return dict(prior) | {"request_id": request.request_id, "duplicate": True}
    target = target_for(request)
    if (target.launch.session_name != policy.herdr_session
            or target.profile != workspace(policy.profile_workspace)):
        raise Refusal("followup_owner_dispatch_required")
    # Admission must never report delivery. In particular, a worker may exit
    # after this probe but before it claims a normal send.
    address = None
    if request.mode != "normal":
        try:
            address, _turn = verify_native(target)
        except Refusal as error:
            if error.code != "followup_session_unavailable":
                raise
    if address is None:
        try:
            verify_pane(target)
        except Refusal as error:
            if error.code != "followup_session_unavailable" or not policy.reopen_closed_tabs:
                raise
            from .reopen import reopen

            return dict(reopen(target, request, policy))
    with herdr.locked(target.mailbox), mailbox(target.mailbox) as conn:
        launch = herdr.read_launch(conn, request)
        if (launch.token, launch.session_id, launch.pane_id) != (
            target.launch.token, target.launch.session_id, target.launch.pane_id,
        ):
            raise Refusal("followup_session_unavailable")
        if address is None:
            presence.require_live(conn, launch, target.cwd)
        reserve = (ledger.stage_boundary if request.mode == "normal"
                   else ledger.stage_control if address is None else ledger.reserve)
        send_id, state, duplicate = reserve(conn, request, launch)
        title = title_in(conn, request.request_id)
    response = {"request_id": request.request_id, "send_id": send_id, "duplicate": duplicate}
    if title is not None:
        response["title"] = title
    if address is None or duplicate:
        return response | {"status": state}
    try:
        admission = send_native(target, request, send_id, address=address)
    except Refusal as error:
        return response | _unconfirmed(target.mailbox, send_id, error.code)
    except (OSError, TimeoutExpired):
        return response | _unconfirmed(target.mailbox, send_id, "followup_native_outcome_unknown")
    with mailbox(target.mailbox) as conn:
        ledger.record_admission(conn, send_id, admission)
    return response | admission


def _retry(request: ledger.Followup) -> ledger.FollowupReceipt | None:
    try:
        target = workspace(request.workspace)
        with mailbox(target, read_only=True) as conn:
            return ledger.retry_receipt(conn, request)
    except FileNotFoundError:
        return None
    except Refusal as error:
        if error.code == "unknown_workspace":
            return None
        raise


def _unconfirmed(target: Path, send_id: str, error: str) -> dict[str, str]:
    with mailbox(target) as conn:
        conn.execute("UPDATE omo_followup_sends SET state='not_confirmed' WHERE send_id=? AND state='reserved'",
                     (send_id,))
    return {"status": "not_confirmed", "error": error}

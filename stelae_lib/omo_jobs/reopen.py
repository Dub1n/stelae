"""Resume a closed named Herdr tab without replaying the original brief."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import NoReturn, NotRequired, TypedDict

from . import followup_ledger as ledger
from . import followup_presence as presence
from . import herdr, retained_session as retained
from .directories import scope, state_root
from .dispatch_policy import DispatchPolicy
from .followup_route import Target
from .mailbox import Refusal, Ticket, mailbox, title_in, workspace


class ReopenReceipt(TypedDict):
    request_id: str
    send_id: str
    status: str
    duplicate: bool
    title: NotRequired[str]
    tab_reopened: NotRequired[bool]
    error: NotRequired[str]


def _require_closed(route: herdr.Route, launch: herdr.Launch) -> None:
    """Only a successful Herdr lookup proving absence permits another tab."""
    if not launch.tab_id:
        raise Refusal("followup_session_unavailable")
    reply = herdr._call(route, "tab", "get", launch.tab_id)
    if reply.returncode == 0:
        raise Refusal("followup_tab_still_open")
    try:
        envelope = json.loads(reply.stdout or reply.stderr)
        if envelope["error"]["code"] == "tab_not_found":
            return
    except (ValueError, TypeError, KeyError):
        raise Refusal("followup_session_unavailable") from None
    raise Refusal("followup_session_unavailable")


def _workspace_id(route: herdr.Route, launch: herdr.Launch, labels: set[str]) -> str | None:
    entries = herdr._query(route, "workspace", "list")["workspaces"]
    ids = [entry["workspace_id"] for entry in entries]
    named = [entry["workspace_id"] for entry in entries if entry["label"] == route.label]
    if launch.workspace_id in ids:
        target = launch.workspace_id
    elif len(named) > 1:
        raise Refusal("herdr_workspace_not_unique")
    else:
        target = named[0] if named else None
    if target is not None:
        tabs = herdr._query(route, "tab", "list", "--workspace", target)["tabs"]
        if any(tab["tab_id"] == launch.tab_id or tab["label"] in labels for tab in tabs):
            raise Refusal("followup_tab_still_open")
    return target


def reopen(target: Target, request: ledger.Followup, policy: DispatchPolicy) -> ReopenReceipt:
    """Fence the replacement under the mailbox and Herdr workspace locks."""
    from .operator import _pane_command, _profile

    route = herdr.Route(policy.herdr_workspace, policy.herdr_session)
    route.validate()
    with herdr.locked(target.mailbox), herdr.locked(state_root()):
        with mailbox(target.mailbox, read_only=True) as conn:
            saved = ledger.retry_receipt(conn, request)
            if saved is not None:
                return _receipt(request, saved["send_id"], saved["status"], saved.get("title"), duplicate=True)
            launch = herdr.read_launch(conn, request)
            proof = retained.retained_in(conn, request, launch)
            title = title_in(conn, request.request_id)
            if (launch != target.launch or launch.state not in {"complete", "failed"}
                    or launch.session_name != route.session_name or presence.is_live(conn, launch, target.cwd)):
                raise Refusal("followup_session_unavailable")
        _require_closed(route, launch)
        if request.mode == "steer":
            raise Refusal("not_steerable")
        if proof is None:
            raise Refusal("followup_transcript_unavailable")
        if scope(request.workspace) != proof.scope:
            raise Refusal("followup_session_unavailable")
        if _profile(policy.profile_workspace, inherit_profile_mcp=proof.inherit_profile_mcp) != target.profile:
            raise Refusal("followup_owner_dispatch_required")
        retained.transcript(target.mailbox, launch, proof)
        label = herdr.tab_label(request.request_id, launch.token, title)
        old_label = herdr.tab_label(request.request_id, launch.token, None)
        workspace_id = _workspace_id(route, launch, {label, old_label, request.request_id})
        with mailbox(target.mailbox) as conn:
            held = conn.execute("""UPDATE omo_retained_sessions SET reopening=1
                WHERE request_id=? AND launch_token=? AND reopening=0""",
                (request.request_id, launch.token)).rowcount
            if held != 1:
                raise Refusal("followup_reopen_unconfirmed")
            send_id, state, _duplicate = ledger.stage_reopen(conn, request, launch)
        response = _receipt(request, send_id, state, title)
        try:
            cwd = str(target.profile / "workspace")
            workspace_id = workspace_id or herdr._create_workspace(route, cwd)
            pane = herdr._create_pane(route, workspace_id, label, cwd)
            with mailbox(target.mailbox) as conn:
                conn.execute("UPDATE omo_launches SET workspace_id=?,tab_id=?,pane_id=? WHERE request_id=?",
                             (pane.workspace_id, pane.tab_id, pane.pane_id, request.request_id))
                conn.execute("UPDATE omo_retained_sessions SET reopening=0,resume_pending=1 WHERE request_id=?",
                             (request.request_id,))
            command = _pane_command(request, policy.profile_workspace, "resume")
            if herdr._call(route, "pane", "run", pane.pane_id, command).returncode:
                raise Refusal("followup_reopen_unconfirmed")
        except (Refusal, OSError, subprocess.TimeoutExpired, KeyError, TypeError, IndexError):
            with mailbox(target.mailbox) as conn:
                conn.execute("UPDATE omo_retained_sessions SET resume_pending=0 WHERE request_id=?",
                             (request.request_id,))
                ledger.retire_uncertain(conn, launch)
            return response | {"status": "not_confirmed", "error": "followup_reopen_unconfirmed"}
        return response | {"tab_reopened": True}


def _receipt(request: Ticket, send_id: str, status: str, title: str | None, *,
             duplicate: bool = False) -> ReopenReceipt:
    response = ReopenReceipt(request_id=request.request_id, send_id=send_id, status=status, duplicate=duplicate)
    if title is not None:
        response["title"] = title
    return response


def run_resumed(ticket: Ticket, profile_selection: str | None) -> NoReturn:
    """Run the saved session only inside the recorded replacement pane."""
    from .operator import _agent_env, _agent_flags, _profile, _stelae_env, _terminal

    _terminal()
    pane = herdr.managed()
    target = workspace(ticket.workspace)
    with herdr.locked(target), mailbox(target) as conn:
        launch = herdr.read_launch(conn, ticket)
        proof = retained.retained_in(conn, ticket, launch)
        if (proof is None or launch.state not in {"complete", "failed"} or not launch.session_name
                or launch.session_name != os.environ.get("HERDR_SESSION", "default")
                or (launch.workspace_id, launch.tab_id, launch.pane_id) !=
                (pane.workspace_id, pane.tab_id, pane.pane_id)
                or scope(ticket.workspace) != proof.scope or launch.session_id is None):
            raise Refusal("herdr_identity_mismatch")
        profile = _profile(profile_selection, inherit_profile_mcp=proof.inherit_profile_mcp)
        if launch.profile != str(profile):
            raise Refusal("herdr_identity_mismatch")
        path = retained.transcript(target, launch, proof)
        last_turn = ledger.last_turn(conn, launch)
        if last_turn >= 2**53 - 1:
            raise Refusal("followup_session_unavailable")
        claimed = conn.execute("""UPDATE omo_retained_sessions SET resume_pending=0
            WHERE request_id=? AND launch_token=? AND resume_pending=1""",
            (ticket.request_id, launch.token)).rowcount
        if claimed != 1:
            raise Refusal("herdr_identity_mismatch")
        with herdr.approved_directory(proof.scope) as fd:
            os.fchdir(fd)
    binary = herdr.linux_binary("omo")
    env = {**_agent_env(profile), **herdr.herdr_env(), **_stelae_env(), "TERM": os.environ.get("TERM", "xterm-256color")}
    env.update(STELAE_OMO_PYTHON=os.path.abspath(sys.executable), STELAE_OMO_SCRIPT=str(herdr.SCRIPT),
               STELAE_OMO_TARGET=str(target), STELAE_OMO_REQUEST=ticket.request_id, STELAE_OMO_TOKEN=launch.token,
               STELAE_OMO_RESUME_SESSION=launch.session_id, STELAE_OMO_RESUME_TURN=str(last_turn))
    flags = _agent_flags(no_tools=launch.no_tools, no_approve=proof.no_approve,
                         auto_permission_preset=proof.auto_permission_preset)
    flags.remove("--no-session")
    hook = Path(__file__).with_name("resume_hook.ts")
    os.execve(binary, [binary, *flags, "--session-dir", str(path.parent), "--session", str(path), "-e", str(hook)], env)

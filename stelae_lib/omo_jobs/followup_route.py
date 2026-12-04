"""Resolve a follow-up to the exact local native thread recorded at launch."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import herdr
from .directories import ALIAS_PATTERN, scope, state_root
from .followup_ledger import Followup
from .launch_proof import _workspace_for
from .mailbox import Refusal, Ticket, mailbox, private_dir, workspace
from .runtime import profile_env


@dataclass(frozen=True, slots=True)
class Target:
    mailbox: Path
    cwd: str
    profile: Path
    launch: herdr.Launch


def _profile(path: str) -> Path:
    target = Path(path)
    root = state_root()
    pattern = {"omo-local": ALIAS_PATTERN, "omo-directories": r"[0-9a-f]{64}"}.get(target.parent.name)
    if target.parent.parent != root or pattern is None or not re.fullmatch(pattern, target.name):
        raise Refusal("followup_session_unavailable")
    for part in (target.parent, target, target / "home", target / "agent"):
        private_dir(part)
    return target


def _launch(conn: sqlite3.Connection, ticket: Ticket, target: Path, cwd: str) -> herdr.Launch:
    launch = herdr.read_launch(conn, ticket)
    if (launch.state not in {"started", "complete", "failed"} or launch.initial_turn is None
            or not launch.pane_id or not launch.tab_id or not launch.session_id
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}", launch.session_id)):
        raise Refusal("followup_session_unavailable")
    if launch.state == "started":
        if launch.payload is None or dict(scope(ticket.workspace)) != {
            key: launch.payload[key] for key in ("cwd", "device", "inode")
        }:
            raise Refusal("followup_session_unavailable")
    else:
        approved = target.name if target.parent.name == "omo-local" and cwd == str(target / "workspace") else cwd
        if _workspace_for(conn, ticket) != approved:
            raise Refusal("followup_session_unavailable")
    return launch


def target_for(ticket: Ticket) -> Target:
    try:
        target = workspace(ticket.workspace)
        cwd = scope(ticket.workspace)["cwd"]
        with mailbox(target, read_only=True) as conn:
            launch = _launch(conn, ticket, target, cwd)
        return Target(target, cwd, _profile(launch.profile), launch)
    except (Refusal, FileNotFoundError):
        raise Refusal("followup_session_unavailable") from None


def _pane_present(launch: herdr.Launch) -> bool:
    route = herdr.Route("OmO", launch.session_name)
    route.validate()
    if launch.session_name is None and launch.context != herdr.context_key():
        return False
    panes = herdr._query(route, "pane", "list", "--workspace", launch.workspace_id).get("panes")
    return isinstance(panes, list) and sum(
        isinstance(pane, dict) and pane.get("pane_id") == launch.pane_id and pane.get("tab_id") == launch.tab_id
        for pane in panes
    ) == 1


def native_call(target: Target, *args: str) -> object:
    command = subprocess.run(
        [herdr.linux_binary("omo"), "thread", *args], cwd=target.cwd, env=profile_env(target.profile),
        capture_output=True, timeout=15, check=False,
    )
    try:
        return json.loads(command.stdout)
    except (ValueError, RecursionError):
        raise Refusal("followup_native_response_invalid") from None


def verify_native(target: Target) -> tuple[str, int | None]:
    """Require the approved pane plus a unique, live, same-profile TUI listing."""
    try:
        verify_pane(target)
        listing = native_call(target, "list", "--state", "running,idle", "--json")
    except (OSError, Refusal, subprocess.TimeoutExpired):
        raise Refusal("followup_session_unavailable") from None
    return _listed_thread(target, listing)


def verify_pane(target: Target) -> None:
    try:
        if _pane_present(target.launch):
            return
    except (OSError, Refusal, subprocess.TimeoutExpired):
        pass
    raise Refusal("followup_session_unavailable")


def _listed_thread(target: Target, listing: object) -> tuple[str, int | None]:
    if not isinstance(listing, dict) or listing.get("kind") != "ok" or not isinstance(listing.get("threads"), list):
        raise Refusal("followup_session_unavailable")
    devices = listing.get("devices", [])
    local = {item["device"] for item in devices if isinstance(item, dict) and item.get("this_device") is True
             and isinstance(item.get("device"), str)} if isinstance(devices, list) else set()
    rows = [row for row in listing["threads"] if isinstance(row, dict)
            and row.get("thread") == target.launch.session_id
            and (row.get("device") is None or (isinstance(row["device"], str) and local == {row["device"]}))
            and row.get("cwd") == target.cwd and row.get("surface") == "tui"
            and row.get("status") == "live" and row.get("state") in {"running", "idle"}]
    if len(rows) != 1:
        raise Refusal("followup_session_unavailable")
    turn = rows[0].get("turn_id")
    if isinstance(turn, str) and re.fullmatch(r"[0-9]{1,16}", turn):
        turn = int(turn)
    return f"here/{rows[0]['thread']}", turn if type(turn) is int and 0 <= turn < 2**53 else None


def send_native(target: Target, request: Followup, send_id: str, *, address: str | None = None) -> dict[str, str]:
    """Use the native transport for explicit modes only; admission is not application."""
    if request.mode == "normal":
        raise Refusal("followup_normal_requires_boundary_transport")
    if address is None:
        address, _turn = verify_native(target)
    mode = "steer" if request.mode == "steer" else "follow_up"
    flags = [] if request.expected_turn is None else ["--expected-turn", str(request.expected_turn)]
    response = native_call(target, "send", "--json", "--mode", mode, *flags,
                           "--idempotency-key", f"stelae-{send_id}", "--", address, request.message)
    if isinstance(response, dict) and response.get("kind") == "error":
        error = response.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if code in ("not_steerable", "turn_conflict"):
            raise Refusal(code)
        if code in ("not_found", "scope_denied", "host_unavailable"):
            raise Refusal("followup_session_unavailable")
        raise Refusal("followup_native_refused")
    if not isinstance(response, dict) or response.get("kind") != "ok" or response.get("thread") not in (
        address, target.launch.session_id,
    ):
        raise Refusal("followup_native_response_invalid")
    delivery = response.get("delivery")
    outcome = delivery.get("kind") if isinstance(delivery, dict) else None
    if outcome == "queued_offline":
        raise Refusal("followup_session_unavailable")
    allowed = ("steered", "queued") if mode == "steer" else ("started", "queued")
    delivery_id = response.get("delivery_id")
    if outcome not in allowed or not isinstance(delivery_id, str) or not delivery_id:
        raise Refusal("followup_native_response_invalid")
    return {"status": "queued" if outcome == "queued" else "admitted", "native_delivery_id": delivery_id}

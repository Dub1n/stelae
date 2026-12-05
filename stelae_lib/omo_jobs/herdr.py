"""Prepare exactly one no-focus Herdr pane for a locally approved brief."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from .directories import DirectoryScope, state_root
from .mailbox import (
    Approval, Refusal, Result, Ticket, claim_in, mailbox, result_in, title_in, workspace,
)

SCRIPT: Final = Path(__file__).resolve().parents[2] / "scripts" / "omo_jobs.py"
LINUX_PATH: Final = "/usr/local/bin:/usr/bin:/bin"
_INSTANCE_IDS: Final = {"HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"}


@dataclass(frozen=True, slots=True)
class Pane:
    workspace_id: str
    tab_id: str
    pane_id: str


class Launch(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    state: Literal["creating", "dispatched", "started", "complete", "failed", "cleared"]
    token: str
    context: str
    session_name: str | None
    workspace_id: str
    tab_id: str | None
    pane_id: str | None
    profile: str
    slack_file: str | None
    slack_channel: str | None
    payload: Approval | None
    session_id: str | None
    input_id: str | None
    initial_turn: int | None
    no_tools: bool
    title: str | None = None


def linux_binary(name: str) -> str:
    binary = shutil.which(name, path=f"{Path.home() / '.local/bin'}:{LINUX_PATH}")
    if binary is None:
        raise Refusal(f"{name}_missing")
    return binary


def managed() -> Pane:
    workspace_id, tab_id, pane_id = (os.environ.get(f"HERDR_{key}_ID")
                                     for key in ("WORKSPACE", "TAB", "PANE"))
    if os.environ.get("HERDR_ENV") != "1" or not (workspace_id and tab_id and pane_id):
        raise Refusal("genuine_managed_shell_required")
    return Pane(workspace_id, tab_id, pane_id)


def herdr_env() -> dict[str, str]:
    return {key: val for key, val in os.environ.items() if key.startswith("HERDR_")}


def context_key() -> str:
    shared = {key: val for key, val in herdr_env().items() if key not in _INSTANCE_IDS}
    return hashlib.sha256(json.dumps(shared, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Route:
    label: str
    session_name: str | None

    def validate(self) -> None:
        if not self.label.strip() or "\0" in self.label:
            raise Refusal("invalid_herdr_workspace")
        if self.session_name is None:
            managed()
        elif (re.fullmatch(r"[a-zA-Z0-9._-]{1,96}", self.session_name) is None
              or self.session_name in {".", ".."}):
            raise Refusal("invalid_herdr_session")


def _call(route: Route, *args: str) -> subprocess.CompletedProcess[bytes]:
    options = ["--session", route.session_name] if route.session_name is not None else []
    env = {"HOME": str(Path.home()), "PATH": LINUX_PATH}
    env.update({key: os.environ[key] for key in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME") if key in os.environ})
    if route.session_name is None:
        env.update(herdr_env())
    return subprocess.run(
        [linux_binary("herdr"), *options, *args], capture_output=True, timeout=15, check=False, env=env,
    )


def _query(route: Route, *args: str) -> dict:
    result = _call(route, *args)
    if result.returncode:
        raise Refusal("herdr_command_failed")
    try:
        envelope = json.loads(result.stdout)
        if not isinstance(envelope, dict) or "error" in envelope:
            raise ValueError
        response = envelope["result"]
    except (ValueError, TypeError, KeyError, RecursionError):
        raise Refusal("invalid_herdr_response") from None
    if not isinstance(response, dict):
        raise Refusal("invalid_herdr_response")
    return response


def _create_workspace(route: Route, cwd: str) -> str:
    created = _query(route, "workspace", "create", "--cwd", cwd,
                     "--label", route.label, "--no-focus")["workspace"]["workspace_id"]
    if _workspace_matches(route) != [created]:
        raise Refusal("herdr_workspace_ambiguous_do_not_redispatch")
    return created


def _workspace_matches(route: Route) -> list[str]:
    matches = [entry["workspace_id"] for entry in _query(route, "workspace", "list")["workspaces"]
               if entry["label"] == route.label]
    if any(not isinstance(item, str) or not item for item in matches):
        raise Refusal("invalid_herdr_response")
    return matches


@contextmanager
def locked(target: Path) -> Iterator[None]:
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(target / "herdr.lock", flags, 0o600), "r+b") as lock:
        info = os.fstat(lock.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise Refusal("unsafe_local_state")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@dataclass(frozen=True, slots=True)
class Dispatch:
    ticket: Ticket
    payload: Approval
    fingerprint: str
    route: Route
    profile: Path
    slack_file: str | None
    slack_channel: str | None
    no_tools: bool
    local_origin: bool = False


def dispatch(target: Path, approved: Dispatch, command: str) -> None:
    """Persist the one-shot fence before tab creation and pane submission."""
    request_id = approved.ticket.request_id
    route = approved.route
    route.validate()
    token = secrets.token_hex(24)
    label = tab_label(request_id, token, approved.payload.get("title"))
    # A named sender must not trigger shell startup in project-controlled content.
    # The pane process enters the approved directory itself after verifying its identity.
    shell_cwd = approved.payload["cwd"] if route.session_name is None else str(approved.profile / "workspace")
    with locked(target):
        with approved_directory(approved.payload):
            pass
        with locked(state_root()):
            matches = _workspace_matches(route)
            if len(matches) > 1:
                raise Refusal("herdr_workspace_not_unique")
            _claim_launch(target, approved, token)
            workspace_id = matches[0] if matches else _create_workspace(route, shell_cwd)
        pane = _create_pane(route, workspace_id, label, shell_cwd)
        with mailbox(target) as conn:
            conn.execute("UPDATE omo_launches SET state='dispatched',workspace_id=?,tab_id=?,pane_id=? WHERE request_id=?",
                         (workspace_id, pane.tab_id, pane.pane_id, request_id))
        # `pane run` uses exit status as its acknowledgement; successful stdout may be empty.
        result = _call(route, "pane", "run", pane.pane_id, command)
        if result.returncode:
            raise Refusal("herdr_command_not_acknowledged_do_not_redispatch")
        from .lifecycle import handoff_in

        with mailbox(target) as conn:
            handoff_in(conn, request_id)


def _claim_launch(target: Path, approved: Dispatch, token: str) -> None:
    with mailbox(target) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS omo_launches (
            request_id TEXT PRIMARY KEY, state TEXT NOT NULL, token TEXT NOT NULL,
            context TEXT NOT NULL, session_name TEXT, workspace_id TEXT NOT NULL, tab_id TEXT, pane_id TEXT,
            profile TEXT NOT NULL, slack_file TEXT, slack_channel TEXT, payload TEXT,
            session_id TEXT, input_id TEXT, initial_turn INTEGER, no_tools INTEGER NOT NULL)""",
        )
        claim_in(conn, approved.ticket, approved.fingerprint)
        named = approved.route.session_name
        conn.execute(
            """INSERT INTO omo_launches
            (request_id,state,token,context,session_name,workspace_id,profile,slack_file,slack_channel,payload,no_tools)
            VALUES(?,'creating',?,?,?,'',?,?,?,?,?)""",
            (approved.ticket.request_id, token, context_key() if named is None else "", named,
             str(approved.profile), approved.slack_file, approved.slack_channel,
             json.dumps(approved.payload), approved.no_tools),
        )
        if approved.local_origin:
            conn.execute("CREATE TABLE IF NOT EXISTS omo_local_launches (request_id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO omo_local_launches VALUES (?)", (approved.ticket.request_id,))


def is_local_origin(conn: sqlite3.Connection, ticket: Ticket) -> bool:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_local_launches'").fetchone()
    return exists is not None and conn.execute(
        "SELECT 1 FROM omo_local_launches WHERE request_id=?", (ticket.request_id,),
    ).fetchone() is not None


def _create_pane(route: Route, workspace_id: str, label: str, cwd: str) -> Pane:
    created = _query(route, "tab", "create", "--workspace", workspace_id, "--cwd", cwd,
                     "--label", label, "--no-focus")
    tab_id, pane_id = created["tab"]["tab_id"], created["root_pane"]["pane_id"]
    tabs = [t for t in _query(route, "tab", "list", "--workspace", workspace_id)["tabs"]
            if t.get("tab_id") == tab_id]
    panes = [p.get("pane_id") for p in _query(route, "pane", "list", "--workspace", workspace_id)["panes"]
             if p.get("tab_id") == tab_id]
    if (not isinstance(tab_id, str) or not tab_id or not isinstance(pane_id, str) or not pane_id
            or len(tabs) != 1 or tabs[0].get("label") != label
            or panes != [pane_id]):
        raise Refusal("herdr_identity_mismatch_do_not_redispatch")
    return Pane(workspace_id, tab_id, pane_id)


def tab_label(request_id: str, token: str, title: str | None) -> str:
    """Return the exact user title or the launch's stable generated label."""
    return title if title is not None else f"omo-{request_id}-{token[:12]}"


def read_launch(conn: sqlite3.Connection, ticket: Ticket) -> Launch:
    conn.row_factory = sqlite3.Row
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_launches'").fetchone()
    row = conn.execute("SELECT * FROM omo_launches WHERE request_id=?", (ticket.request_id,)).fetchone() if exists else None
    if row is None:
        raise Refusal("herdr_approval_required")
    values = dict(row)
    payload = values["payload"]
    return Launch.model_validate({
        **values, "payload": None if payload is None else json.loads(payload),
        "title": title_in(conn, ticket.request_id),
    })


def start(target: Path, ticket: Ticket, profile: Path) -> Launch:
    pane = managed()
    with locked(target), mailbox(target) as conn:
        launch = read_launch(conn, ticket)
        correct_session = (launch.context == context_key() if launch.session_name is None
                           else launch.session_name == os.environ.get("HERDR_SESSION", "default"))
        if (launch.state != "dispatched" or launch.payload is None
                or (launch.workspace_id, launch.tab_id, launch.pane_id) !=
                (pane.workspace_id, pane.tab_id, pane.pane_id)
                or not correct_session or launch.profile != str(profile)):
            raise Refusal("herdr_identity_mismatch")
        with approved_directory(launch.payload) as fd:
            os.fchdir(fd)
        conn.execute("UPDATE omo_launches SET state='started' WHERE request_id=?", (ticket.request_id,))
        return launch


def _confirm_pane_gone(launch: Launch) -> None:
    if (launch.state not in {"dispatched", "started"} or not launch.session_name
            or not launch.workspace_id or not launch.tab_id or not launch.pane_id):
        raise Refusal("runtime_state_unknown")
    route = Route("OmO", launch.session_name)
    try:
        route.validate()
        panes = _query(route, "pane", "list", "--workspace", launch.workspace_id).get("panes")
    except (Refusal, OSError, subprocess.TimeoutExpired):
        raise Refusal("runtime_state_unknown") from None
    if not isinstance(panes, list) or any(
        not isinstance(pane, dict)
        or any(not isinstance(pane.get(key), str) or not pane[key] for key in ("pane_id", "tab_id"))
        for pane in panes
    ):
        raise Refusal("runtime_state_unknown")
    if any(pane["pane_id"] == launch.pane_id for pane in panes):
        raise Refusal("herdr_pane_still_present")


def clear_stale(ticket: Ticket) -> Result:
    """Release only a stopped named Herdr launch, retaining both history rows."""
    target = workspace(ticket.workspace)
    with locked(target), mailbox(target) as conn:
        current = result_in(conn, ticket)
        if current["status"] == "cleared":
            return current
        if current["status"] != "running":
            raise Refusal("not_running")
        try:
            launch = read_launch(conn, ticket)
        except (Refusal, ValueError):
            raise Refusal("runtime_state_unknown") from None
        _confirm_pane_gone(launch)
        _clear_in(conn, ticket)
        response = Result(status="cleared", request_id=ticket.request_id)
        if "title" in current:
            response["title"] = current["title"]
        return response


def record_worker_exit(target: Path, ticket: Ticket, admitted: Launch) -> None:
    """Called only by the launcher after reaping its own worker."""
    with locked(target), mailbox(target) as conn:
        current = read_launch(conn, ticket)
        if (admitted.session_name is not None and current.state == "started"
                and current.token == admitted.token and current.pane_id == admitted.pane_id
                and result_in(conn, ticket)["status"] == "running"):
            _clear_in(conn, ticket)


def _clear_in(conn: sqlite3.Connection, ticket: Ticket) -> None:
    conn.execute(
        "UPDATE jobs SET state='cleared', finished_at=STRFTIME('%Y-%m-%d %H:%M:%f','now') WHERE request_id=?",
        (ticket.request_id,),
    )
    conn.execute("UPDATE omo_launches SET state='cleared', payload=NULL WHERE request_id=?", (ticket.request_id,))


@contextmanager
def approved_directory(payload: DirectoryScope) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(payload["cwd"], flags)
    except OSError:
        raise Refusal("approval_mismatch") from None
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (payload["device"], payload["inode"]):
            raise Refusal("approval_mismatch")
        yield fd
    finally:
        os.close(fd)

"""Authorize notifications using the private launch record for the exact ticket."""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import herdr, metadata, progress, slack
from .mailbox import Refusal, Ticket, claim_in, mailbox, settle_in


@dataclass(frozen=True, slots=True)
class Notification:
    state: slack.Terminal
    recipient: slack.Destination | None
    workspace: str | None
    local_origin: bool = False


@dataclass(frozen=True, slots=True)
class HeadlessLaunch:
    target: Path
    ticket: Ticket
    token: str

    @classmethod
    def claim(cls, delivery: HeadlessApproval) -> HeadlessLaunch:
        token = secrets.token_hex(24)
        recipient = delivery.recipient
        with mailbox(delivery.target) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS omo_headless_launches (
                request_id TEXT PRIMARY KEY, token TEXT NOT NULL, finished_at TEXT,
                slack_file TEXT, slack_channel TEXT)""")
            claim_in(conn, delivery.ticket, delivery.fingerprint)
            record_workspace(conn, delivery.ticket, delivery.target, delivery.cwd)
            conn.execute("INSERT INTO omo_headless_launches VALUES (?,?,NULL,?,?)",
                         (delivery.ticket.request_id, token, str(recipient.path) if recipient else None,
                          recipient.channel if recipient else None))
        return cls(delivery.target, delivery.ticket, token)

    def finish(self, output: bytes | None, progress_tail: progress.Tail | None = None, *,
               execution_metadata: metadata.Capture | None = None) -> None:
        with mailbox(self.target) as conn:
            row = conn.execute("SELECT token, finished_at FROM omo_headless_launches WHERE request_id=?",
                               (self.ticket.request_id,)).fetchone()
            if (row is None or row[1] is not None or not secrets.compare_digest(row[0], self.token)
                    or not settle_in(conn, self.ticket, output)):
                raise Refusal("glyph_launch_mismatch")
            if output is not None:
                progress.save(conn, self.ticket.request_id, progress.ORIGINAL, progress_tail)
                metadata.save(conn, self.ticket.request_id, execution_metadata)
            conn.execute("""UPDATE omo_headless_launches SET finished_at=(
                SELECT finished_at FROM jobs WHERE request_id=?) WHERE request_id=?""",
                         (self.ticket.request_id, self.ticket.request_id))


@dataclass(frozen=True, slots=True)
class HeadlessApproval:
    target: Path
    ticket: Ticket
    fingerprint: str
    cwd: str
    recipient: slack.Destination | None


def record_workspace(conn: sqlite3.Connection, ticket: Ticket, target: Path, cwd: str) -> None:
    """Keep the approved repo path (or enrolled alias) after the launch brief is cleared."""
    selection = target.name if target.parent.name == "omo-local" and cwd == str(target / "workspace") else cwd
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_launch_workspaces (
        request_id TEXT PRIMARY KEY, workspace TEXT NOT NULL)""")
    conn.execute("INSERT INTO omo_launch_workspaces VALUES (?,?)", (ticket.request_id, selection))


def _workspace_for(conn: sqlite3.Connection, ticket: Ticket) -> str | None:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='omo_launch_workspaces' AND type='table'").fetchone()
    if not exists:
        return None
    row = conn.execute("SELECT workspace FROM omo_launch_workspaces WHERE request_id=?", (ticket.request_id,)).fetchone()
    return row[0] if row is not None else None


def _recipient(path: str | None, channel: str | None) -> slack.Destination | None:
    return slack.destination(Path(path) if path is not None else None, channel)


def _headless_receipt(conn: sqlite3.Connection, ticket: Ticket, finished: str) -> tuple[str | None, str | None] | None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='omo_headless_launches' AND type='table'").fetchone():
        row = conn.execute("""SELECT slack_file, slack_channel FROM omo_headless_launches
            WHERE request_id=? AND finished_at=?""", (ticket.request_id, finished)).fetchone()
        if row is not None:
            return row[0], row[1]
    return None


def verified_completion(ticket: Ticket, target: Path) -> Notification:
    """A terminal mailbox result alone never authorizes Events or Slack."""
    with mailbox(target, read_only=True) as conn:
        row = conn.execute("SELECT state, finished_at FROM jobs WHERE request_id=?", (ticket.request_id,)).fetchone()
        if row is None or row[0] not in {"complete", "failed"} or not row[1]:
            raise Refusal("not_terminal")
        state, finished = row
        headless = _headless_receipt(conn, ticket, finished)
        if headless is not None:
            return Notification(state, _recipient(*headless), _workspace_for(conn, ticket))
        try:
            launch = herdr.read_launch(conn, ticket)
        except Refusal as exc:
            if exc.code != "herdr_approval_required":
                raise
            raise Refusal("glyph_launch_mismatch") from None
        if (launch.state != state or not launch.pane_id or not launch.session_id
                or (launch.initial_turn is None and (state != "failed" or not launch.input_id))):
            raise Refusal("glyph_launch_mismatch")
        return Notification(state, _recipient(launch.slack_file, launch.slack_channel),
                            _workspace_for(conn, ticket), herdr.is_local_origin(conn, ticket))

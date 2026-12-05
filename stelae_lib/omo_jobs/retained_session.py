"""Exact, private OmO transcripts for named Herdr workers."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

from . import herdr
from .directories import DirectoryScope
from .mailbox import Refusal, Ticket, mailbox, private_dir


@dataclass(frozen=True, slots=True)
class RetainedSession:
    scope: DirectoryScope
    no_approve: bool
    auto_permission_preset: bool
    inherit_profile_mcp: bool


def session_dir(target: Path, launch: herdr.Launch, *, create: bool = False) -> Path:
    if re.fullmatch(r"[a-f0-9]{48}", launch.token) is None:
        raise Refusal("followup_session_unavailable")
    root = private_dir(target / "sessions", create=create)
    return private_dir(root / launch.token, create=create)


def retain(target: Path, ticket: Ticket, launch: herdr.Launch) -> Path:
    """Bind persistence to the original approval before starting OmO."""
    payload = launch.payload
    if payload is None:
        raise Refusal("herdr_identity_mismatch")
    folder = session_dir(target, launch, create=True)
    with mailbox(target) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS omo_retained_sessions (
            request_id TEXT PRIMARY KEY, launch_token TEXT NOT NULL, cwd TEXT NOT NULL,
            device INTEGER NOT NULL, inode INTEGER NOT NULL, no_approve INTEGER NOT NULL,
            auto_permission_preset INTEGER NOT NULL, inherit_profile_mcp INTEGER NOT NULL,
            reopening INTEGER NOT NULL DEFAULT 0, resume_pending INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("INSERT INTO omo_retained_sessions VALUES (?,?,?,?,?,?,?,?,0,0)", (
            ticket.request_id, launch.token, payload["cwd"], payload["device"], payload["inode"],
            bool(payload.get("no_approve")), bool(payload.get("auto_permission_preset")),
            bool(payload.get("inherit_profile_mcp")),
        ))
    return folder


def retained_in(conn: sqlite3.Connection, ticket: Ticket, launch: herdr.Launch) -> RetainedSession | None:
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_retained_sessions'",
    ).fetchone() is None:
        return None
    row = conn.execute("""SELECT cwd,device,inode,no_approve,auto_permission_preset,inherit_profile_mcp
        FROM omo_retained_sessions WHERE request_id=? AND launch_token=?""",
        (ticket.request_id, launch.token)).fetchone()
    if row is None:
        return None
    cwd, device, inode, no_approve, auto, inherit = row
    return RetainedSession(DirectoryScope(cwd=cwd, device=device, inode=inode),
                           bool(no_approve), bool(auto), bool(inherit))


def transcript(target: Path, launch: herdr.Launch, retained: RetainedSession) -> Path:
    """Require one exact session file, not the workspace's most recent session."""
    try:
        return _transcript(target, launch, retained)
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise Refusal("followup_transcript_unavailable") from None


def _transcript(target: Path, launch: herdr.Launch, retained: RetainedSession) -> Path:
    if launch.session_id is None or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}", launch.session_id) is None:
        raise Refusal("followup_transcript_unavailable")
    folder = session_dir(target, launch)
    matches = list(folder.glob(f"*_{launch.session_id}.jsonl"))
    if len(matches) != 1:
        raise Refusal("followup_transcript_unavailable")
    path = matches[0]
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise Refusal("followup_transcript_unavailable")
        raw = source.readline(16_385)
        if len(raw) > 16_384:
            raise Refusal("followup_transcript_unavailable")
        header = json.loads(raw)
    if (not isinstance(header, dict) or header.get("type") != "session"
            or header.get("id") != launch.session_id or header.get("cwd") != retained.scope["cwd"]):
        raise Refusal("followup_transcript_unavailable")
    return path

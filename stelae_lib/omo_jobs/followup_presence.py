"""Attest the exact worker process when native listing cannot see the TUI."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from .herdr import Launch
from .mailbox import Refusal


def _birth(pid: int, cwd: str) -> str | None:
    proc = Path("/proc") / str(pid)
    try:
        if proc.stat().st_uid != os.getuid() or os.readlink(proc / "cwd") != cwd:
            return None
        stat = (proc / "stat").read_text(encoding="utf-8")
        fields = stat.rsplit(")", 1)[1].split()
        if fields[0] in {"Z", "X"}:
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        return f"{boot}:{fields[19]}"
    except (OSError, IndexError, UnicodeError):
        return None


def register(conn: sqlite3.Connection, launch: Launch, *, pid: int, cwd: str, agent_dir: str,
             approved_cwd: str | None = None) -> bool:
    # Only the launch-authenticated worker handler may call this.
    expected_cwd = launch.payload["cwd"] if launch.payload is not None else approved_cwd
    if expected_cwd != cwd or str(Path(launch.profile) / "agent") != agent_dir:
        return False
    birth = _birth(pid, cwd)
    if birth is None:
        return False
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_followup_workers (
        launch_token TEXT PRIMARY KEY, session_id TEXT NOT NULL, pid INTEGER NOT NULL,
        birth TEXT NOT NULL, cwd TEXT NOT NULL
    )""")
    conn.execute("INSERT OR IGNORE INTO omo_followup_workers VALUES (?,?,?,?,?)",
                 (launch.token, launch.session_id, pid, birth, cwd))
    return True


def revoke(conn: sqlite3.Connection, launch: Launch) -> None:
    if _exists(conn):
        conn.execute("DELETE FROM omo_followup_workers WHERE launch_token=? AND session_id=?",
                     (launch.token, launch.session_id))


def _exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='omo_followup_workers' AND type='table'",
    ).fetchone() is not None


def require_live(conn: sqlite3.Connection, launch: Launch, cwd: str) -> None:
    if not is_live(conn, launch, cwd):
        raise Refusal("followup_session_unavailable")


def is_live(conn: sqlite3.Connection, launch: Launch, cwd: str) -> bool:
    row = conn.execute("""SELECT pid, birth FROM omo_followup_workers
        WHERE launch_token=? AND session_id=? AND cwd=?""",
        (launch.token, launch.session_id, cwd)).fetchone() if _exists(conn) else None
    return row is not None and _birth(row[0], cwd) == row[1]

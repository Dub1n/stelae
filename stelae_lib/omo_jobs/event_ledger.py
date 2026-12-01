"""The private subscription/claim store and per-event transport receipts."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import Final, TypedDict

from . import webhook
from .directories import state_root
from .mailbox import private_dir

ACK_WINDOW_SECONDS: Final = 60


class DeliveryStats(TypedDict):
    attempted: int
    http_2xx: int
    http_non_2xx: int
    http_unknown: int
    acknowledged: int
    both: int
    http_2xx_awaiting_ack: int
    http_2xx_without_ack: int
    ack_with_non_2xx: int
    ack_with_unknown_http: int


@contextmanager
def store(*, create: bool = False) -> Iterator[sqlite3.Connection]:
    base = state_root()
    root = private_dir(base / "omo-events", create=create)
    if create:
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    db = root / "events.sqlite"
    os.close(webhook.private_file(db, create=create))
    for ending in ("-journal", "-wal", "-shm"):
        try:
            fd = webhook.private_file(db.with_name(db.name + ending))
        except FileNotFoundError:
            continue
        os.close(fd)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True, timeout=0.5)) as conn, conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("BEGIN IMMEDIATE")
        if create:
            conn.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
                scope TEXT PRIMARY KEY, id TEXT NOT NULL, url TEXT NOT NULL, secret TEXT NOT NULL,
                old_secret TEXT, rotation_until REAL, started REAL NOT NULL,
                expires REAL NOT NULL, verified_until REAL NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS claims (
                scope TEXT NOT NULL, request_id TEXT NOT NULL, finished_at TEXT NOT NULL,
                event_id TEXT NOT NULL UNIQUE, claimed_at REAL NOT NULL, attempted_at REAL,
                acknowledged_at REAL, PRIMARY KEY (scope, request_id, finished_at))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS delivery_responses (
            event_id TEXT NOT NULL PRIMARY KEY REFERENCES claims(event_id),
            http_status INTEGER NOT NULL CHECK (http_status BETWEEN 100 AND 999))""")
        yield conn


def record_http_response(event_id: str, status: int) -> None:
    """Record the observed status once, only for the event that actually attempted delivery."""
    with store() as conn:
        conn.execute("""INSERT INTO delivery_responses(event_id, http_status)
            SELECT event_id, ? FROM claims WHERE event_id=? AND attempted_at IS NOT NULL
            ON CONFLICT(event_id) DO NOTHING""", (status, event_id))


def statistics(scope: str | None = None) -> DeliveryStats:
    """Count transport and app receipts from the same claim rows, without exposing IDs."""
    try:
        with store() as conn:
            attempted, accepted, non_2xx, unknown, acked, both, pending, ack_other, ack_unknown = conn.execute(
                """WITH attempts AS (
                    SELECT attempted_at, acknowledged_at IS NOT NULL AS acked,
                        http_status BETWEEN 200 AND 299 AS is_2xx
                    FROM claims LEFT JOIN delivery_responses USING (event_id)
                    WHERE attempted_at IS NOT NULL AND (? IS NULL OR scope=?)
                )
                SELECT count(*), count(CASE WHEN is_2xx THEN 1 END),
                    count(CASE WHEN NOT is_2xx THEN 1 END), count(CASE WHEN is_2xx IS NULL THEN 1 END),
                    count(CASE WHEN acked THEN 1 END), count(CASE WHEN is_2xx AND acked THEN 1 END),
                    count(CASE WHEN is_2xx AND NOT acked AND attempted_at>? THEN 1 END),
                    count(CASE WHEN NOT is_2xx AND acked THEN 1 END),
                    count(CASE WHEN is_2xx IS NULL AND acked THEN 1 END) FROM attempts""",
                (scope, scope, time.time() - ACK_WINDOW_SECONDS),
            ).fetchone()
    except FileNotFoundError:
        attempted = accepted = non_2xx = unknown = acked = both = pending = ack_other = ack_unknown = 0
    return DeliveryStats(
        attempted=attempted, http_2xx=accepted, http_non_2xx=non_2xx, http_unknown=unknown,
        acknowledged=acked, both=both, http_2xx_awaiting_ack=pending, http_2xx_without_ack=accepted - both - pending,
        ack_with_non_2xx=ack_other, ack_with_unknown_http=ack_unknown,
    )

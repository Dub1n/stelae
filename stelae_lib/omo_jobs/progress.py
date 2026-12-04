"""One immutable assistant-text excerpt per settled result, not a reader cursor."""

from __future__ import annotations

import sqlite3
from typing import Annotated, NotRequired

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter
from typing_extensions import TypedDict

BLOCKS = 3
TEXT_BYTES = 3072
ORIGINAL = -1


class Tail(TypedDict):
    blocks: list[str]
    gap: bool
    truncated: bool


class WithProgress(TypedDict):
    progress_tail: NotRequired[Tail]


class Capture(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    blocks: Annotated[list[Annotated[str, StringConstraints(max_length=TEXT_BYTES)]], Field(max_length=BLOCKS)]
    gap: bool
    truncated: bool


def extend(tail: Tail, texts: list[str]) -> Tail:
    """Keep the newest contiguous suffix, with UTF-8 clipping on the newest block."""
    from .wait import visible

    blocks = tail["blocks"].copy()
    gap, truncated = tail["gap"], tail["truncated"]
    for text in texts:
        if not text.strip():
            continue
        shown, clipped = visible(text, TEXT_BYTES)
        truncated |= clipped
        if not shown.strip():
            continue
        blocks.append(shown)
        while len(blocks) > 1 and (len(blocks) > BLOCKS or sum(len(b.encode()) for b in blocks) > TEXT_BYTES):
            blocks.pop(0)
            gap = True
    return Tail(blocks=blocks, gap=gap, truncated=truncated)


_TAIL = TypeAdapter(Tail)


def save(conn: sqlite3.Connection, request_id: str, turn_id: int, tail: Capture | Tail | None) -> None:
    if tail is None:
        return
    data = (extend(Tail(blocks=[], gap=tail.gap, truncated=tail.truncated), tail.blocks)
            if isinstance(tail, Capture) else tail)
    conn.execute("""CREATE TABLE IF NOT EXISTS omo_progress_tails (
        request_id TEXT NOT NULL, turn_id INTEGER NOT NULL, tail TEXT NOT NULL,
        PRIMARY KEY(request_id, turn_id))""")
    conn.execute("INSERT INTO omo_progress_tails VALUES (?,?,?)", (request_id, turn_id, _TAIL.dump_json(data).decode()))


def load(conn: sqlite3.Connection, request_id: str, turn_id: int = ORIGINAL) -> WithProgress:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_progress_tails'").fetchone():
        row = conn.execute("SELECT tail FROM omo_progress_tails WHERE request_id=? AND turn_id=?",
                           (request_id, turn_id)).fetchone()
        if row is not None:
            return {"progress_tail": _TAIL.validate_json(row[0])}
    return {}

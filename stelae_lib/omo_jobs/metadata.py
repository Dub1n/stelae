"""Validated assistant metadata, written only alongside a terminal receipt."""

from __future__ import annotations

import sqlite3
from typing import Annotated, NotRequired

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from typing_extensions import TypedDict

_Identifier = Annotated[str, StringConstraints(pattern=r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z")]
_TokenCount = Annotated[int, Field(gt=0, le=2**53 - 1)]


class Usage(TypedDict):
    total_tokens: int


class AssistantMetadata(TypedDict):
    provider: str
    model: NotRequired[str]
    usage: NotRequired[Usage]


class WithMetadata(TypedDict):
    metadata: NotRequired[AssistantMetadata]


class UsageCapture(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    total_tokens: _TokenCount


class Capture(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    provider: _Identifier
    model: _Identifier | None = None
    usage: UsageCapture | None = None

    @field_validator("provider", "model")
    @classmethod
    def visible_identifier(cls, value: str | None) -> str | None:
        from .wait import visible

        if value is not None and visible(value, 128) != (value, False):
            raise ValueError("unsafe metadata identifier")
        return value

    def receipt(self) -> AssistantMetadata:
        result = AssistantMetadata(provider=self.provider)
        if self.model is not None:
            result["model"] = self.model
        if self.usage is not None:
            result["usage"] = Usage(total_tokens=self.usage.total_tokens)
        return result


def _capture(raw: object) -> Capture | None:
    if raw is None:
        return None
    try:
        return Capture.model_validate(raw)
    except ValidationError:
        return None  # Metadata must not block a correlated terminal receipt.


OptionalCapture = Annotated[Capture | None, BeforeValidator(_capture)]


def from_assistant(message: dict[str, object]) -> Capture | None:
    """Project the authoritative JSONL assistant message, not stream deltas or config."""
    if (message.get("role") != "assistant" or message.get("stopReason") not in ("stop", "length")
            or message.get("failureSource") == "local"):
        return None
    data: dict[str, object] = {
        "provider": message.get("provider"), "model": message.get("responseModel"),
    }
    usage = message.get("usage")
    if (data["provider"] == "chatgpt-subscription" and message.get("api") == "openai-codex-responses"
            and isinstance(usage, dict)):
        # Zero is the adapter's no-metering sentinel. Cost is calculated, not billed.
        total = usage.get("totalTokens")
        if type(total) is int and 0 < total <= 2**53 - 1:
            data["usage"] = {"total_tokens": total}
    return _capture(data)


def save(conn: sqlite3.Connection, request_id: str, capture: Capture | None, *, send_id: str = "") -> None:
    if capture is not None:
        conn.execute("""CREATE TABLE IF NOT EXISTS omo_receipt_metadata (
            request_id TEXT NOT NULL, send_id TEXT NOT NULL, evidence TEXT NOT NULL,
            PRIMARY KEY(request_id, send_id))""")
        conn.execute("INSERT INTO omo_receipt_metadata VALUES (?,?,?)",
                     (request_id, send_id, capture.model_dump_json(exclude_none=True)))


def _load(conn: sqlite3.Connection, request_id: str, send_id: str) -> WithMetadata:
    if not conn.execute("""SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='omo_receipt_metadata'""").fetchone():
        return {}
    row = conn.execute("SELECT evidence FROM omo_receipt_metadata WHERE request_id=? AND send_id=?",
                       (request_id, send_id)).fetchone()
    if row is None:
        return {}
    try:
        return {"metadata": Capture.model_validate_json(row[0]).receipt()}
    except ValidationError:
        return {}


def load_original(conn: sqlite3.Connection, request_id: str) -> WithMetadata:
    """Return a merge-ready field, or an empty mapping for a legacy/no-evidence receipt."""
    return _load(conn, request_id, "")


def load_followup(conn: sqlite3.Connection, request_id: str, send_id: str) -> WithMetadata:
    return _load(conn, request_id, send_id)

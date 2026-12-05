"""Job completion subscriptions for the bundle's single authenticated owner.

The proxy owns authentication and capability advertisement. A subscription
uses one exact workspace or explicitly selects all verified Glyph workspaces.
There is no wildcard path matching or replay.
"""
# noqa: SIZE_OK — Keep the subscription, publication claim and acknowledgment invariants together.

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Final, Literal, NotRequired, TypedDict, assert_never

from pydantic import Field, JsonValue, StringConstraints, ValidationError

from . import progress, webhook
from .event_diagnostics import subscription_failure, subscription_stage
from .event_ledger import ACK_WINDOW_SECONDS, DeliveryStats, record_http_response, statistics, store
from .launch_proof import verified_completion
from .mailbox import Empty, Refusal, Ticket, mailbox, private_dir, result_in, workspace

METHODS: Final = frozenset({"events/list", "events/subscribe", "events/unsubscribe"})
CALLBACK_HOST_FILE: Final = webhook.CALLBACK_HOST_FILE
CANDIDATE_HOST_FILE: Final = webhook.CANDIDATE_HOST_FILE
EVENT_NAME: Final = "omo.job_finished"
ALL_GLYPH_WORKSPACES: Final = "all_glyph_workspaces"
DEFAULT_TTL_MS: Final = 300_000
MAX_TTL_MS: Final = 600_000
INLINE_REPLY_CHARACTERS: Final = 3000
_VERIFY_SECONDS: Final = 60
_MAX_SUBSCRIPTIONS: Final = 32
_MAX_CLAIMS: Final = 4096
_REQUEST_ID: Final = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{7,63}$"
_EVENT_ID_PATTERN: Final = r"^evt_[A-Za-z0-9_-]{32}$"
_STATE_ERRORS = (OSError, Refusal, sqlite3.Error, ValueError, RuntimeError)
Terminal = Literal["complete", "failed"]
Json = JsonValue


class ProtocolError(Exception):
    """Only fixed JSON-RPC codes, messages, and categorized reasons cross IPC."""

    def __init__(self, code: int, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = {"reason": reason} if reason is not None else None


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    event_id: str
    attempted_at: float  # UTC Unix seconds, not the mailbox's event timestamp.


class DeliveryBatch(list[DeliveryReceipt]):
    """Only real POST attempts are iterable; the outcome explains an empty batch."""

    def __init__(self, *, receipt: DeliveryReceipt | None = None,
                 empty: Literal["no_subscription", "not_attempted"] = "not_attempted") -> None:
        super().__init__([receipt] if receipt is not None else [])
        self.outcome: Literal["no_subscription", "not_attempted", "attempted"] = (
            "attempted" if receipt is not None else empty
        )


class CompletionData(progress.WithProgress):
    request_id: str
    state: Terminal
    workspace: NotRequired[str]
    reply: NotRequired[str]
    reply_truncated: NotRequired[bool]
    reply_note: NotRequired[str]
    followup_id: NotRequired[str]
    send_ids: NotRequired[list[str]]
    turn_id: NotRequired[int]


@dataclass(frozen=True, slots=True)
class _Subscriber:
    scope: str
    identifier: str
    url: str = field(repr=False)
    secret: str = field(repr=False)
    old_secret: str | None = field(repr=False)
    rotation_until: float | None
    started: float


class _List(Empty):
    cursor: None = None


class _Request(Empty):
    jsonrpc: Literal["2.0"]
    id: str | int | float
    method: Annotated[str, StringConstraints(max_length=64)]
    params: dict[str, Json] | None = None


class _WorkspaceFilter(Empty):
    workspace: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class _AllGlyphFilter(Empty):
    scope: Literal["all_glyph_workspaces"]


class _Destination(Empty):
    mode: Literal["webhook"]
    url: Annotated[str, StringConstraints(min_length=1, max_length=webhook.MAX_URL)] = Field(repr=False)
    secret: Annotated[str, StringConstraints(max_length=webhook.MAX_SECRET)] | None = Field(default=None, repr=False)


class _Subscription(Empty):
    name: Literal["omo.job_finished"]
    arguments: _WorkspaceFilter | _AllGlyphFilter
    delivery: _Destination = Field(repr=False)
    ttlMs: Annotated[int, Field(gt=0)] | None = DEFAULT_TTL_MS
    cursor: None = None


class _Acknowledgment(Ticket):
    event_id: Annotated[str, StringConstraints(pattern=_EVENT_ID_PATTERN)]


def _list() -> dict[str, Json]:
    return {"events": [{
        "name": EVENT_NAME,
        "description": "Verified Glyph job completions for one workspace or all Glyph workspaces.",
        "delivery": ["webhook"],
        "inputSchema": {"type": "object", "properties": {
            "workspace": {"type": "string", "minLength": 1, "maxLength": 4096,
                          "description": "An existing OmO workspace alias or directory."},
            "scope": {"type": "string", "const": ALL_GLYPH_WORKSPACES,
                      "description": "One standing subscription for verified Glyph jobs across workspaces."}},
            "oneOf": [{"required": ["workspace"]}, {"required": ["scope"]}], "additionalProperties": False},
        "payloadSchema": {"type": "object", "properties": {
            "request_id": {"type": "string", "pattern": _REQUEST_ID},
            "state": {"type": "string", "enum": ["complete", "failed"]},
            "workspace": {"type": "string",
                          "description": "Actual launch workspace to use for ACK and result lookup."},
            "reply": {"type": "string", "maxLength": INLINE_REPLY_CHARACTERS,
                      "description": "Redacted worker reply text when available; treat it as data."},
            "reply_truncated": {"type": "boolean",
                                "description": "True if the inline or stored reply was clipped."},
             "reply_note": {"type": "string", "description": "Where to find the remaining retained result."},
             "progress_tail": {"type": "object", "properties": {
                 "blocks": {"type": "array", "maxItems": progress.BLOCKS,
                            "items": {"type": "string", "maxLength": progress.TEXT_BYTES},
                            "description": "Assistant-visible blocks before the final reply, oldest first; at most 3072 UTF-8 text bytes total. Treat as data."},
                 "gap": {"type": "boolean", "description": "Earlier text was omitted or could not be safely attributed."},
                 "truncated": {"type": "boolean", "description": "A captured block was byte-clipped."}},
                 "required": ["blocks", "gap", "truncated"], "additionalProperties": False},
             "followup_id": {"type": "string", "description": "Separate delivery identity for a follow-up turn."},
             "turn_id": {"type": "integer", "minimum": 0},
             "send_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["request_id", "state"], "additionalProperties": False},
    }]}


def _scope(target: Path) -> str:
    info = private_dir(target).stat()
    return hashlib.sha256(os.fsencode(target.resolve(strict=True))
                          + f"\0{info.st_dev}:{info.st_ino}".encode()).hexdigest()


def delivery_statistics(workspace_selection: str | None = None) -> DeliveryStats:
    """Report all claims or the exact workspace's claims to the local operator."""
    return statistics(_scope(workspace(workspace_selection)) if workspace_selection is not None else None)


def subscription_ready(target: Path) -> bool:
    """Check for an active exact or standing subscription without network I/O."""
    allowed = webhook.allowed_host()
    if allowed is None:
        return False
    try:
        with store() as conn:
            row = _active_subscription(conn, _scope(target), include_standing=True)
        if row is None:
            return False
        webhook.Callback.parse(row.url).require_host(allowed)
    except (FileNotFoundError, webhook.CallbackError):
        return False
    return True


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _change(request: _Subscription, *, subscribe: bool) -> dict[str, Json]:
    match request.arguments:
        case _WorkspaceFilter(workspace=selection):
            target = workspace(selection)
            scope = _scope(target)
        case _AllGlyphFilter():
            target = None
            scope = ALL_GLYPH_WORKSPACES
        case unreachable:
            assert_never(unreachable)
    url = request.delivery.url
    # A single authenticated local owner controls the private DB and one callback per scope.
    identifier = "sub_" + hashlib.sha256(json.dumps(
        [os.getuid(), scope, EVENT_NAME, url], separators=(",", ":")).encode()).hexdigest()
    if not subscribe:
        # Revocation is local and must keep working after callback config is removed.
        try:
            with store() as conn:
                conn.execute("DELETE FROM subscriptions WHERE scope=? AND id=?", (scope, identifier))
        except FileNotFoundError:
            return {}
        return {}
    if request.delivery.secret is None:
        raise ProtocolError(-32602, "Invalid params")
    key = webhook.decode_secret(request.delivery.secret)
    callback = webhook.Callback.parse(url)
    allowed = webhook.allowed_host()
    if allowed != callback.host:
        webhook.record_candidate(callback.host)
    callback.require_host(allowed)
    subscription_stage("callback_allowed")
    if target is not None:
        with mailbox(target, read_only=True) as conn:
            conn.execute("SELECT request_id FROM jobs LIMIT 1").fetchone()
    return _activate(request, scope, identifier, callback, key)


def _activate(request: _Subscription, scope: str, identifier: str,
              callback: webhook.Callback, key: bytes) -> dict[str, Json]:
    query = """SELECT id, secret, old_secret, rotation_until,
        started, expires, verified_until FROM subscriptions WHERE scope=?"""
    with store(create=True) as conn:
        row = conn.execute(query, (scope,)).fetchone()
        now = time.time()
        if row is None and conn.execute("SELECT count(*) FROM subscriptions WHERE expires>?", (now,)
                                        ).fetchone()[0] >= _MAX_SUBSCRIPTIONS:
            raise ProtocolError(-32602, "Invalid params")
    active = row is not None and row[5] > now
    if active and row[0] != identifier:
        raise ProtocolError(-32602, "Invalid params")
    same_key = active and secrets.compare_digest(webhook.decode_secret(row[1]), key)
    if not same_key or row[6] <= now:
        webhook.verify(callback, identifier, key)
        verified_until = time.time() + _VERIFY_SECONDS
    else:
        subscription_stage("verification_cached")
        verified_until = row[6]
    with store() as conn:
        if webhook.allowed_host() != callback.host:
            raise webhook.CallbackError("host_denied")
        if conn.execute(query, (scope,)).fetchone() != row:
            raise ProtocolError(-32602, "Invalid params")
        now = time.time()
        # Expiry frees subscription capacity but never discards claim/ack evidence.
        conn.execute("DELETE FROM subscriptions WHERE expires<=?", (now,))
        if conn.execute("SELECT count(*) FROM subscriptions WHERE scope<>?", (scope,)
                        ).fetchone()[0] >= _MAX_SUBSCRIPTIONS:
            raise ProtocolError(-32602, "Invalid params")
        active = row is not None and row[5] > now
        old = until = None
        if active and not same_key:
            old, until = row[1], now + _VERIFY_SECONDS
        elif active and row[3] is not None and row[3] > now:
            old, until = row[2], row[3]
        ttl = MAX_TTL_MS if request.ttlMs is None else min(request.ttlMs, MAX_TTL_MS)
        expires = now + ttl / 1000
        conn.execute("INSERT OR REPLACE INTO subscriptions VALUES(?,?,?,?,?,?,?,?,?)",
                     (scope, identifier, request.delivery.url, request.delivery.secret, old, until,
                      row[4] if active else now, expires, verified_until))
    return {"id": identifier, "refreshBefore": _iso(expires), "cursor": None, "truncated": False}


def rpc(method: str, params: dict[str, Json]) -> dict[str, Json]:
    """Dispatch only the Events methods; the proxy supplies the JSON-RPC envelope."""
    try:
        match method:
            case "events/list":
                _List.model_validate(params)
                return _list()
            case "events/subscribe" | "events/unsubscribe":
                return _change(_Subscription.model_validate(params), subscribe=method == "events/subscribe")
            case _:
                raise ProtocolError(-32601, "Method not found")
    except webhook.CallbackError as exc:
        if str(exc) == "invalid_secret":
            raise ProtocolError(-32602, "Invalid params") from None
        raise ProtocolError(-32015, "CallbackEndpointError", str(exc)) from None
    except (ValidationError, FileNotFoundError, Refusal, UnicodeError):
        raise ProtocolError(-32602, "Invalid params") from None
    except _STATE_ERRORS:
        raise ProtocolError(-32603, "Internal error") from None


def rpc_input(raw: bytes) -> dict[str, Json]:
    """Decode the proxy's bounded command request and return its result/error envelope."""
    subscribe = False
    try:
        if not raw or len(raw) > 12_288:
            raise ProtocolError(-32600, "Invalid Request")
        request = _Request.model_validate_json(raw)
        subscribe = request.method == "events/subscribe"
        if subscribe:
            subscription_stage("received")
        result = rpc(request.method, request.params or {})
        if subscribe:
            subscription_stage("result_ready")
        return {"result": result}
    except ValidationError:
        return {"error": {"code": -32600, "message": "Invalid Request"}}
    except ProtocolError as exc:
        if subscribe:
            subscription_failure(exc.code, exc.data["reason"] if exc.data is not None else None)
        error: dict[str, Json] = {"code": exc.code, "message": exc.message}
        if exc.data is not None:
            error["data"] = dict(exc.data)
        return {"error": error}


def _completed(ticket: Ticket, status: Terminal, target: Path) -> tuple[str, CompletionData] | None:
    data = CompletionData(request_id=ticket.request_id, state=status)
    proof = verified_completion(ticket, target)
    if proof.state != status or proof.local_origin:
        return None
    if proof.workspace is not None:
        data["workspace"] = proof.workspace
    with mailbox(target, read_only=True) as conn:
        row = conn.execute("SELECT finished_at FROM jobs WHERE request_id=? AND state=?",
                           (ticket.request_id, status)).fetchone()
        if row is None or row[0] is None:
            return None
        data.update(progress.load(conn, ticket.request_id))
        if status == "complete":
            result = result_in(conn, ticket)
            reply = result.get("output", "")
            excerpt = len(reply) > INLINE_REPLY_CHARACTERS
            retained_truncated = result.get("truncated", False)
            data["reply"] = reply[:INLINE_REPLY_CHARACTERS]
            data["reply_truncated"] = excerpt or retained_truncated
            if excerpt:
                note = "The rest of the retained reply is available via omo_get_result."
                if retained_truncated:
                    note += " The retained reply was also truncated."
                data["reply_note"] = note
            elif retained_truncated:
                data["reply_note"] = "The retained reply was already truncated; omo_get_result returns that retained text."
    return row[0], data


def _timestamp(value: str | datetime) -> float:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _active_subscription(conn: sqlite3.Connection, scope: str, *, include_standing: bool,
                         occurrence: float | None = None) -> _Subscriber | None:
    """Prefer an exact subscriber so the standing subscription never duplicates it."""
    standing = ALL_GLYPH_WORKSPACES if include_standing else scope
    now = time.time()
    row = conn.execute("""SELECT scope,id,url,secret,old_secret,rotation_until,started FROM subscriptions
        WHERE scope IN (?,?) AND expires>? AND started<? ORDER BY (scope=?) DESC LIMIT 1""",
                       (scope, standing, now, occurrence if occurrence is not None else now, scope)).fetchone()
    return _Subscriber(*row) if row is not None else None


def _post_claim(data: CompletionData, scope: str, finished: str, occurrence: float) -> DeliveryBatch:
    request_id = data["request_id"]
    claim = f"{data['followup_id']}:{finished}" if "followup_id" in data else finished
    now = time.time()
    with store() as conn:
        prior = conn.execute("""SELECT event_id, attempted_at FROM claims
            WHERE scope=? AND request_id=? AND finished_at=?""", (scope, request_id, claim)).fetchone()
        if prior:
            return DeliveryBatch(receipt=DeliveryReceipt(*prior)) if prior[1] is not None else DeliveryBatch()
        sub = _active_subscription(conn, scope, include_standing="workspace" in data, occurrence=occurrence)
        if sub is None or occurrence > now:
            return DeliveryBatch(empty="no_subscription")
        callback = webhook.Callback.parse(sub.url)
        callback.require_host(webhook.allowed_host())
        keys = (webhook.decode_secret(sub.secret),)
        if sub.old_secret is not None and sub.rotation_until is not None and sub.rotation_until > now:
            keys += (webhook.decode_secret(sub.old_secret),)
        if conn.execute("SELECT count(*) FROM claims").fetchone()[0] >= _MAX_CLAIMS:
            return DeliveryBatch()
        event_id = "evt_" + secrets.token_urlsafe(24)
        conn.execute("INSERT INTO claims VALUES(?,?,?,?,?,NULL,NULL)",
                     (scope, request_id, claim, event_id, now))

    attempted_at = None

    def mark_attempt() -> bool:
        nonlocal attempted_at
        if webhook.allowed_host() != callback.host:
            return False
        with store() as conn:
            stamp = time.time()
            active = conn.execute("""SELECT 1 FROM subscriptions WHERE scope=? AND id=? AND started=?
                AND secret=? AND old_secret IS ? AND expires>?
                AND (?=1 OR rotation_until>?)""",
                (sub.scope, sub.identifier, sub.started, sub.secret, sub.old_secret,
                 stamp, len(keys), stamp)).fetchone()
            if not active:
                return False
            changed = conn.execute("UPDATE claims SET attempted_at=? WHERE event_id=? AND attempted_at IS NULL",
                                   (stamp, event_id)).rowcount
        if changed == 1:
            attempted_at = stamp
        return changed == 1

    body = json.dumps({"eventId": event_id, "name": EVENT_NAME, "timestamp": _iso(occurrence),
                       "data": data, "cursor": None}, ensure_ascii=False, separators=(",", ":")).encode()
    try:
        http_status = webhook.deliver(callback, webhook.Message(sub.identifier, event_id, body), keys,
                                      before_send=mark_attempt)
        if http_status is not None:
            record_http_response(event_id, http_status)
    except (webhook.CallbackError, *_STATE_ERRORS):
        # The committed attempt counts even if a write or response failed.
        if attempted_at is None:
            return DeliveryBatch()
    return DeliveryBatch(receipt=DeliveryReceipt(event_id, attempted_at) if attempted_at is not None else None)


def publish(ticket: Ticket, status: Terminal, *, target: Path,
            finished_at: str | datetime | None = None) -> DeliveryBatch:
    """Try once after commit; a one-shot claim is never replayed after a crash.

    An optional higher-precision occurrence must agree with the durable mailbox
    second. With only a whole-second timestamp, ambiguous same-second jobs
    are skipped rather than delivering a potentially pre-subscription job.
    """
    if status not in {"complete", "failed"} or not re.fullmatch(_REQUEST_ID, ticket.request_id):
        return DeliveryBatch()
    try:
        completion = _completed(ticket, status, target)
        if completion is None:
            return DeliveryBatch()
        finished, data = completion
        recorded = _timestamp(finished)
        occurrence = _timestamp(finished_at) if finished_at is not None else recorded
        if int(occurrence) != int(recorded):
            return DeliveryBatch()
        return _post_claim(data, _scope(target), finished, occurrence)
    except FileNotFoundError:
        return DeliveryBatch(empty="no_subscription")
    except webhook.CallbackError:
        return DeliveryBatch(empty="no_subscription")  # Local authorization no longer matches.
    except _STATE_ERRORS:
        return DeliveryBatch()


def _ack(ticket: Ticket, event_id: str, *, target: Path | None, write: bool) -> bool:
    if re.fullmatch(_EVENT_ID_PATTERN, event_id) is None:
        return False
    try:
        scope = _scope(target if target is not None else workspace(ticket.workspace))
        with store() as conn:
            key = (scope, ticket.request_id, event_id)
            row = conn.execute("""SELECT attempted_at,acknowledged_at FROM claims
                WHERE scope=? AND request_id=? AND event_id=?""", key).fetchone()
            if row is None or row[0] is None:
                return False
            if row[1] is not None:
                return True
            now = time.time()
            if not write or not row[0] <= now < row[0] + ACK_WINDOW_SECONDS:
                return False
            conn.execute("""UPDATE claims SET acknowledged_at=?
                WHERE scope=? AND request_id=? AND event_id=?""", (now, *key))
            return True
    except (FileNotFoundError, Refusal):
        return False
    except _STATE_ERRORS:
        raise ProtocolError(-32603, "Internal error") from None


def acknowledge(ticket: Ticket, event_id: str) -> dict[str, bool]:
    """Accept an explicit in-window acknowledgment; repeats are idempotent."""
    return {"acknowledged": _ack(ticket, event_id, target=None, write=True)}


def ack_tool(raw: bytes) -> dict[str, bool]:
    """Parse the native command's workspace, request ID and opaque Events ID."""
    request = _Acknowledgment.model_validate_json(raw)
    try:
        return acknowledge(request, request.event_id)
    except ProtocolError:
        raise Refusal("local_operation_failed_do_not_redispatch") from None


def is_acknowledged(ticket: Ticket, event_id: str, *, target: Path) -> bool:
    """Check the durable acknowledgment; a trusted local hook may use its known target."""
    return _ack(ticket, event_id, target=target, write=False)

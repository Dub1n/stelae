"""Exact briefs and their private, per-workspace SQLite mailbox."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Final, Literal, NotRequired, TypedDict

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .directories import ALIAS_PATTERN, DirectoryScope, directory, directory_scope, is_alias, profile, scope, state_root
from . import progress
from .lifecycle import Lifecycle
from .metadata import AssistantMetadata, load_original

MAX_BYTES: Final = 4096
RESULT_BYTES: Final = 8192  # Match the native settled hook's terminal capture budget.
Alias = Annotated[str, StringConstraints(pattern=ALIAS_PATTERN)]
RequestId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{7,63}$")]


def _title(text: str) -> str:
    if not text.strip() or not text.isprintable():
        raise ValueError("title must be 1–120 printable, nonblank characters")
    return text


Title = Annotated[str, StringConstraints(min_length=1, max_length=120), AfterValidator(_title)]


def _exact_brief(text: str) -> str:
    if not text.strip() or "\0" in text or len(text.encode("utf-8", errors="strict")) > MAX_BYTES:
        raise ValueError("brief must be nonempty UTF-8 within the byte limit")
    return text


BriefText = Annotated[str, StringConstraints(min_length=1, max_length=MAX_BYTES), AfterValidator(_exact_brief)]


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Ticket(Empty):
    workspace: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    request_id: RequestId


class Brief(Ticket):
    brief: BriefText
    title: Title | None = None
    no_tools: bool = False
    no_approve: bool = False
    auto_permission_preset: bool = False
    inherit_profile_mcp: bool = False


class Wait(Ticket):
    timeout_seconds: Annotated[float, Field(ge=0, le=90, allow_inf_nan=False)] = 90
    cursor: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}:[0-9]{1,10}$")] | None = None


class ResultQuery(Ticket):
    include_progress: bool = False


MODELS: Final = {"health": Empty, "send": Brief, "result": ResultQuery, "wait": Wait}


class Refusal(Exception):
    """Stable public error code with no request or config details."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Approval(DirectoryScope):
    kind: Literal["brief"]
    brief: str
    title: NotRequired[str]
    no_tools: NotRequired[Literal[True]]
    no_approve: NotRequired[Literal[True]]
    auto_permission_preset: NotRequired[Literal[True]]
    inherit_profile_mcp: NotRequired[Literal[True]]


class _StoredApproval(Empty):
    cwd: str
    device: int
    inode: int
    kind: Literal["brief"]
    brief: BriefText
    no_tools: bool = False
    no_approve: bool = False
    auto_permission_preset: bool = False
    inherit_profile_mcp: bool = False

    def payload(self) -> Approval:
        payload = Approval(kind=self.kind, brief=self.brief, **self.scope())
        if self.no_tools:
            payload["no_tools"] = True
        if self.no_approve:
            payload["no_approve"] = True
        if self.auto_permission_preset:
            payload["auto_permission_preset"] = True
        if self.inherit_profile_mcp:
            payload["inherit_profile_mcp"] = True
        return payload

    def scope(self) -> DirectoryScope:
        return DirectoryScope(cwd=self.cwd, device=self.device, inode=self.inode)


class Submission(TypedDict):
    status: str
    request_id: str
    duplicate: bool
    title: NotRequired[str]


class Result(progress.WithProgress):
    status: str
    request_id: str
    title: NotRequired[str]
    output: NotRequired[str]
    truncated: NotRequired[bool]
    lifecycle: NotRequired[Lifecycle]
    metadata: NotRequired[AssistantMetadata]


def private_dir(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refusal("unsafe_local_state")
    return path


def _scratch(alias: str, *, enroll: bool = False) -> Path:
    base = private_dir(state_root() / "omo-local", create=enroll)
    target = base / alias
    if enroll:
        target.mkdir(mode=0o700)
    private_dir(target)
    for name in ("workspace", "home", "agent"):
        private_dir(target / name, create=enroll)
    return target


def workspace(alias: str, *, enroll: bool = False) -> Path:
    """Resolve the private profile, or exclusively enroll a scratch alias."""
    try:
        if not enroll:
            selected = directory(alias)
            if selected is not None:
                return profile(selected)
        elif not is_alias(alias):
            raise Refusal("invalid_directory")
        return _scratch(alias, enroll=enroll)
    except FileNotFoundError:
        raise Refusal("unknown_workspace") from None


def _check_state_file(info: os.stat_result) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise Refusal("unsafe_local_state")


@contextmanager
def mailbox(target: Path, *, initialize: bool = False, read_only: bool = False,
            timeout: float = 2) -> Iterator[sqlite3.Connection]:
    """Open a private mailbox transaction, optionally creating its schema."""
    private_dir(target)
    path = target / "mailbox.sqlite"
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags | (os.O_CREAT if initialize and not read_only else 0), 0o600)
    except OSError:
        if path.is_symlink():
            raise Refusal("unsafe_local_state") from None
        raise
    with os.fdopen(fd, "rb") as stream:
        _check_state_file(os.fstat(stream.fileno()))
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            _check_state_file(path.with_name(path.name + suffix).lstat())
        except FileNotFoundError:
            continue
    database = f"{path.as_uri()}?mode=ro" if read_only else f"{path.as_uri()}?mode=rw"
    with closing(sqlite3.connect(database, uri=True, timeout=timeout)) as conn, conn:
        if not read_only:
            conn.execute("PRAGMA secure_delete=ON")
        conn.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        if initialize and not read_only:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, brief TEXT,
                    state TEXT NOT NULL, output TEXT, truncated INTEGER DEFAULT 0,
                    submitted_at TEXT DEFAULT CURRENT_TIMESTAMP, claimed_at TEXT, finished_at TEXT
                )
            """)
        yield conn


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def title_in(conn: sqlite3.Connection, request_id: str) -> str | None:
    """Return the immutable first-submission title, if one was supplied."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_titles'"
    ).fetchone()
    if exists is None:
        return None
    row = conn.execute("SELECT title FROM omo_titles WHERE request_id=?", (request_id,)).fetchone()
    return None if row is None else row[0]


def requests_for_title(conn: sqlite3.Connection, title: str) -> list[str]:
    """Return at most two request IDs with an exact stored title."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_titles'"
    ).fetchone()
    if exists is None:
        return []
    return [row[0] for row in conn.execute(
        "SELECT request_id FROM omo_titles WHERE title=? ORDER BY request_id LIMIT 2", (title,),
    )]


def submit(job: Brief) -> Submission:
    if job.no_tools and job.inherit_profile_mcp:
        raise Refusal("inherit_profile_mcp_no_tools_conflict")
    try:
        selected = directory(job.workspace)
        target = profile(selected, create=True) if selected is not None else _scratch(job.workspace)
    except FileNotFoundError:
        raise Refusal("unknown_workspace") from None
    cwd = selected if selected is not None else target / "workspace"
    payload = Approval(kind="brief", brief=job.brief, **directory_scope(cwd))
    if job.no_tools:
        payload["no_tools"] = True
    if job.no_approve:
        payload["no_approve"] = True
    if job.auto_permission_preset:
        payload["auto_permission_preset"] = True
    if job.inherit_profile_mcp:
        payload["inherit_profile_mcp"] = True
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    fingerprint = _digest(encoded)
    with mailbox(target) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS authorizations (request_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        row = conn.execute("SELECT fingerprint, state FROM jobs WHERE request_id=?", (job.request_id,)).fetchone()
        if row:
            legacy_match = (selected is None and not job.no_tools and not job.no_approve
                            and not job.auto_permission_preset and not job.inherit_profile_mcp
                            and row[0] == _digest(job.brief)
                            and not conn.execute("SELECT 1 FROM authorizations WHERE request_id=?",
                                                 (job.request_id,)).fetchone())
            if row[0] != fingerprint and not legacy_match:
                raise Refusal("request_conflict")
            saved_title = title_in(conn, job.request_id)
            response = Submission(status=row[1], request_id=job.request_id, duplicate=True)
            if saved_title is not None:
                response["title"] = saved_title
            return response
        total, active = conn.execute(
            "SELECT count(*), count(CASE WHEN state IN ('queued','running') THEN 1 END) FROM jobs"
        ).fetchone()
        if total >= 256 or active >= 8:
            raise Refusal("mailbox_full")
        conn.execute("INSERT INTO jobs(request_id,fingerprint,brief,state) VALUES(?,?,?,'queued')",
                     (job.request_id, fingerprint, job.brief))
        conn.execute("INSERT INTO authorizations VALUES(?,?)", (job.request_id, encoded))
        response = Submission(status="queued", request_id=job.request_id, duplicate=False)
        if job.title is not None:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS omo_titles (request_id TEXT PRIMARY KEY, title TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO omo_titles VALUES(?,?)", (job.request_id, job.title))
            response["title"] = job.title
        return response


def result_in(conn: sqlite3.Connection, ticket: Ticket) -> Result:
    from .wait import visible

    row = conn.execute("SELECT state, output, truncated FROM jobs WHERE request_id=?",
                       (ticket.request_id,)).fetchone()
    if row is None:
        raise Refusal("unknown_request")
    response = Result(status=row[0], request_id=ticket.request_id)
    title = title_in(conn, ticket.request_id)
    if title is not None:
        response["title"] = title
    if row[0] == "complete":
        response["output"], clipped = visible(row[1] or "", RESULT_BYTES)
        response["truncated"] = bool(row[2]) or clipped
        response.update(load_original(conn, ticket.request_id))
    return response


def result(ticket: Ticket) -> Result:
    with mailbox(workspace(ticket.workspace), read_only=True) as conn:
        response = result_in(conn, ticket)
        if isinstance(ticket, ResultQuery):
            from .lifecycle import snapshot

            response["lifecycle"] = snapshot(conn, ticket.request_id)
            if ticket.include_progress:
                response.update(progress.load(conn, ticket.request_id))
        return response


def _has_authorizations(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='authorizations'").fetchone() is not None


def _verified_approval(encoded: str, fingerprint: str) -> _StoredApproval:
    try:
        if _digest(encoded) == fingerprint:
            return _StoredApproval.model_validate_json(encoded)
    except (ValidationError, UnicodeError):
        raise Refusal("approval_mismatch") from None
    raise Refusal("approval_mismatch")


def review(ticket: Ticket) -> tuple[Approval, str]:
    target = workspace(ticket.workspace)
    with mailbox(target, read_only=True) as conn:
        row = conn.execute("SELECT fingerprint, brief FROM jobs WHERE request_id=? AND state='queued'",
                           (ticket.request_id,)).fetchone()
        if row is None:
            raise Refusal("not_queued")
        saved = conn.execute("SELECT payload FROM authorizations WHERE request_id=?",
                             (ticket.request_id,)).fetchone() if _has_authorizations(conn) else None
        saved_title = title_in(conn, ticket.request_id)
    fingerprint, brief = row
    try:
        if saved:
            parsed = _verified_approval(saved[0], fingerprint)
            if parsed.brief != brief:
                raise Refusal("approval_mismatch")
        else:
            # Only original scratch jobs used the unsalted brief fingerprint.
            if (target.parent.name != "omo-local" or not isinstance(brief, str)
                    or _digest(brief) != fingerprint):
                raise Refusal("approval_mismatch")
            parsed = _StoredApproval(kind="brief", brief=brief, **directory_scope(target / "workspace"))
    except (ValidationError, UnicodeError):
        raise Refusal("approval_mismatch") from None
    payload = parsed.payload()
    if saved_title is not None:
        payload["title"] = saved_title
    return payload, fingerprint


def claim_in(conn: sqlite3.Connection, ticket: Ticket, fingerprint: str | None = None) -> None:
    """Claim within the caller's write transaction."""
    if conn.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
        raise Refusal("workspace_busy")
    has_authorizations = _has_authorizations(conn)
    if fingerprint is not None and has_authorizations:
        saved = conn.execute(
            "SELECT payload FROM authorizations JOIN jobs USING (request_id) "
            "WHERE request_id=? AND state='queued' AND fingerprint=?",
            (ticket.request_id, fingerprint),
        ).fetchone()
        if saved and _verified_approval(saved[0], fingerprint).scope() != scope(ticket.workspace):
            raise Refusal("approval_mismatch")
    changed = conn.execute(
        "UPDATE jobs SET state='running', claimed_at=CURRENT_TIMESTAMP, brief=NULL "
        "WHERE request_id=? AND state='queued' AND (? IS NULL OR fingerprint=?)",
        (ticket.request_id, fingerprint, fingerprint),
    )
    if changed.rowcount != 1:
        raise Refusal("not_queued")
    if has_authorizations:
        conn.execute("DELETE FROM authorizations WHERE request_id=?", (ticket.request_id,))


def claim(ticket: Ticket, fingerprint: str | None = None) -> None:
    with mailbox(workspace(ticket.workspace)) as conn:
        claim_in(conn, ticket, fingerprint)


def settle(ticket: Ticket, output: bytes | None, *, target: Path | None = None,
           truncated: bool = False) -> None:
    with mailbox(target if target is not None else workspace(ticket.workspace)) as conn:
        settle_in(conn, ticket, output, truncated=truncated)


def settle_in(conn: sqlite3.Connection, ticket: Ticket, output: bytes | None, *,
              truncated: bool = False) -> bool:
    from .wait import visible

    text, clipped = visible(output.decode("utf-8", errors="ignore"), RESULT_BYTES) if output is not None else (None, False)
    changed = conn.execute(
        "UPDATE jobs SET state=?, output=?, truncated=?, finished_at=STRFTIME('%Y-%m-%d %H:%M:%f','now') "
        "WHERE request_id=? AND state='running'",
        ("failed" if text is None else "complete", text.strip() if text is not None else None,
         truncated or clipped or (output is not None and len(output) > RESULT_BYTES), ticket.request_id),
    )
    return changed.rowcount == 1

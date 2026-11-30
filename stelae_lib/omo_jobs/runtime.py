"""Shared runner collection and local coordinator review; no runner launch."""

from __future__ import annotations

import json
import math
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Final

from .directories import DirectoryScope, scope
from .mailbox import Approval, Refusal, Ticket, review, workspace
from .runner_events import RunnerEvents

_RUN_SECONDS: Final = 90
_RAW_BYTES: Final = 16_385  # One extra byte lets the caller detect excess.


def profile_env(target: Path) -> dict[str, str]:
    """Build an allowlisted environment without inheriting credentials."""
    home = target / "home"
    return {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "OMO_CODING_AGENT_DIR": str(target / "agent"),
        "SENPI_CODING_AGENT_DIR": str(target / "agent"),
        "PATH": f"{Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PI_OFFLINE": "1",
    }


def collect(proc: subprocess.Popen[bytes], stdout: int, runner_events: RunnerEvents | None = None) -> bytes:
    """Drain stdout within a deadline; kill unfinished runs on failure."""
    deadline = time.monotonic() + _RUN_SECONDS
    captured = bytearray()
    poller = select.poll()
    completed = False
    try:
        poller.register(stdout, select.POLLIN)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not poller.poll(math.ceil(remaining * 1000)):
                raise Refusal("omo_timeout")
            chunk = os.read(stdout, 4096)
            if not chunk:
                break
            if runner_events is None:
                captured.extend(chunk[:_RAW_BYTES - len(captured)])
            else:
                runner_events.feed(chunk)
        try:
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise Refusal("omo_timeout") from None
        if code:
            raise Refusal("omo_failed")
        completed = True
        return bytes(captured) if runner_events is None else runner_events.output
    finally:
        if not completed:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                proc.kill()  # A caller may not have launched a new session.


def review_for_approval(ticket: Ticket) -> tuple[Approval, str]:
    """Require an exact reply on a local terminal and return the unchanged review."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Refusal("local_terminal_required")
    target = workspace(ticket.workspace)
    payload, fingerprint = review(ticket)
    expected = DirectoryScope(cwd=payload["cwd"], device=payload["device"], inode=payload["inode"])
    if scope(ticket.workspace) != expected:
        raise Refusal("approval_mismatch")
    print(json.dumps({"approval_for_review": payload}, ensure_ascii=True), flush=True)
    try:
        confirmation = input(f"Type {ticket.request_id} to approve this exact brief: ")
    except EOFError:
        raise Refusal("not_approved") from None
    if confirmation != ticket.request_id:
        raise Refusal("not_approved")
    try:
        unchanged = (workspace(ticket.workspace) == target and scope(ticket.workspace) == expected
                     and review(ticket) == (payload, fingerprint))
    except Refusal:
        raise Refusal("approval_mismatch") from None
    if not unchanged:
        raise Refusal("approval_mismatch")
    return payload, fingerprint

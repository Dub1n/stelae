"""Credential-free subscription diagnostics for the one-request Events command."""

from __future__ import annotations

import syslog
from typing import Literal

Stage = Literal[
    "received", "callback_allowed", "challenge_sent", "challenge_response",
    "challenge_verified", "verification_cached", "result_ready",
]


def _log(priority: int, message: str) -> None:
    syslog.openlog("stelae-omo-events", syslog.LOG_PID)
    syslog.syslog(priority, message)


def subscription_stage(stage: Stage, *, http_status: int | None = None) -> None:
    detail = "" if http_status is None else f" http_status={http_status}"
    _log(syslog.LOG_INFO, f"subscription stage={stage}{detail}")


def subscription_failure(code: int, reason: str | None) -> None:
    """Report only the fixed protocol code and internal error category."""
    detail = "" if reason is None else f" reason={reason}"
    _log(syslog.LOG_WARNING, f"subscription stage=error rpc_code={code}{detail}")


def completion_response(status: int) -> None:
    """Record HTTP receipt separately from the application's completion ACK."""
    priority = syslog.LOG_INFO if 200 <= status < 300 else syslog.LOG_WARNING
    _log(priority, f"delivery stage=response http_status={status}")

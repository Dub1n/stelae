"""Optional, one-shot Slack status notification for a locally approved job."""

from __future__ import annotations

import http.client
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from .mailbox import Refusal, Ticket, private_dir

TOKEN_FILE_ENV: Final = "STELAE_OMO_SLACK_TOKEN_FILE"
CHANNEL_ENV: Final = "STELAE_OMO_SLACK_CHANNEL"
Terminal = Literal["complete", "failed"]


@dataclass(frozen=True, slots=True)
class Destination:
    path: Path
    channel: str

def destination(path: Path | None, channel: str | None) -> Destination | None:
    if path is None and channel is None:
        return None
    if path is None or channel is None or re.fullmatch(r"[CGD][A-Z0-9]{8,31}", channel, re.ASCII) is None:
        raise Refusal("invalid_slack_destination")
    return Destination(path.expanduser().absolute(), channel)


def _credential(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_nlink != 1):
            raise Refusal("unsafe_slack_token_file")
        raw = stream.read(263)
    token = raw.removesuffix(b"\n")
    if re.fullmatch(rb"xoxb-[A-Za-z0-9-]{10,256}", token, re.ASCII) is None:
        raise Refusal("invalid_slack_token")
    return token.decode("ascii")


def _claim(target: Path, request_id: str, state: Terminal) -> Path:
    directory = private_dir(target / "slack-relay-attempts", create=True)
    receipt = directory / request_id
    try:
        fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Refusal("already_attempted_no_retry") from None
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(f"{request_id} {state}\n")
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return receipt


def _transport(token: str, payload: bytes) -> tuple[int, bytes]:
    """Fixed direct HTTPS endpoint; do not use proxies, redirects, or retries."""
    conn = http.client.HTTPSConnection("slack.com", timeout=5)
    try:
        conn.request("POST", "/api/chat.postMessage", payload,
                     {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        response = conn.getresponse()
        return response.status, response.read(4097)
    finally:
        conn.close()


@dataclass(frozen=True, slots=True)
class Notice:
    ticket: Ticket
    state: Terminal
    channel: str
    followup_id: str | None = None


def _post(token: str, notice: Notice, send: Callable[[str, bytes], tuple[int, bytes]]) -> None:
    text = (f"OMO_FOLLOWUP_FINISHED {notice.ticket.request_id} {notice.followup_id} {notice.state}"
            if notice.followup_id else f"OMO_JOB_FINISHED {notice.ticket.request_id} {notice.state}")
    payload = {"channel": notice.channel, "text": text,
               "unfurl_links": False, "unfurl_media": False, "parse": "none"}
    try:
        status, body = send(token, json.dumps(payload).encode("ascii"))
    except (OSError, http.client.HTTPException):
        raise Refusal("delivery_unknown_no_retry") from None
    try:
        result = json.loads(body) if len(body) <= 4096 else None
    except (ValueError, RecursionError):
        result = None
    if status != 200 or not isinstance(result, dict) or result.get("ok") is not True or result.get("channel") != notice.channel:
        raise Refusal("delivery_unconfirmed_no_retry")


@dataclass(frozen=True, slots=True)
class Delivery:
    ticket: Ticket
    target: Path
    state: Terminal
    followup_id: str | None = None


def notify(delivery: Delivery, recipient: Destination | None) -> str:
    if recipient is None:
        return "slack_token_not_configured"
    try:
        token = _credential(recipient.path)
        receipt = _claim(delivery.target, delivery.followup_id or delivery.ticket.request_id, delivery.state)
        _post(token, Notice(delivery.ticket, delivery.state, recipient.channel, delivery.followup_id), _transport)
        # An attempt is not proof of acceptance; record the receipt only after Slack confirms.
        with os.fdopen(os.open(receipt, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW), "w", encoding="ascii") as log:
            log.write("accepted\n")
            log.flush()
            os.fsync(log.fileno())
    except Refusal as error:
        return error.code
    except OSError:
        return "slack_relay_io_failed"
    return "sent"

"""Signed, direct HTTPS transport for the OmO Events webhook envelope."""

from __future__ import annotations

import base64
import binascii
import fcntl
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import stat
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Final
from urllib.parse import urlsplit

from stelae_lib.config_overlays import config_home

from .directories import state_root
from .event_diagnostics import completion_response, subscription_stage
from .mailbox import Refusal, private_dir

CALLBACK_HOST_FILE: Final = "omo-events-callback-host"
CANDIDATE_HOST_FILE: Final = "callback-candidate-host"
MAX_URL: Final = 2048
MAX_SECRET: Final = 94  # "whsec_" plus up to 64 base64-encoded bytes.
_RESPONSE_BYTES: Final = 4096
_DNS_SECONDS: Final = 1.0
_HTTPS_SECONDS: Final = 3.0
_DNS_SLOTS = threading.BoundedSemaphore(4)
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_DNS_TLD = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_GLOBAL_V6 = ipaddress.IPv6Network("2000::/3")
_SPECIAL_V6 = tuple(map(ipaddress.IPv6Network, ("2001::/23", "2002::/16", "3fff::/20")))
_SPECIAL_V4 = tuple(map(ipaddress.IPv4Network, ("192.0.0.0/24", "192.88.99.0/24")))


class CallbackError(Exception):
    """A safe, fixed callback failure reason, never input or a transport exception."""


def private_file(path: Path, *, create: bool = False, write: bool = False) -> int:
    """Open only an owner-private regular file with no link aliases."""
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR if write else os.O_RDONLY)
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        os.close(fd)
        raise Refusal("unsafe_events_state")
    return fd


def allowed_host() -> str | None:
    root = config_home()
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Refusal("unsafe_events_config")
    try:
        fd = private_file(root / CALLBACK_HOST_FILE)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        value = stream.read(255)
    if not value.isascii() or len(value) > 254:
        raise CallbackError("invalid_callback_host")
    return hostname(value.decode().removesuffix("\n"))


def record_candidate(host: str) -> None:
    """Save only the last untrusted candidate, never a source of authorization."""
    if not host.endswith((".openai.com", ".chatgpt.com")):
        return
    try:
        root = private_dir(state_root() / "omo-events", create=True)
        fd = private_file(root / CANDIDATE_HOST_FILE, create=True, write=True)
        with os.fdopen(fd, "r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stream.write((hostname(host) + "\n").encode("ascii"))
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, Refusal, CallbackError, ValueError, RuntimeError):
        return  # A diagnostic failure cannot change the refusal or authorize egress.


def hostname(value: str) -> str:
    """Accept a bare DNS name only, not a URL, suffix pattern, or numeric address."""
    host = value.lower()
    labels = host.split(".")
    if (not value.isascii() or len(value) > 253 or len(labels) < 2
            or not _DNS_TLD.fullmatch(labels[-1])
            or not all(_DNS_LABEL.fullmatch(label) for label in labels)):
        raise CallbackError("invalid_callback_host")
    return host


@dataclass(frozen=True, slots=True)
class Callback:
    host: str
    target: str = field(repr=False)

    @classmethod
    def parse(cls, value: str) -> Callback:
        if (not value or len(value) > MAX_URL or not value.isascii()
                or any(ord(char) <= 32 or ord(char) >= 127 for char in value)
                or "\\" in value or "#" in value):
            raise CallbackError("invalid_url")
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise CallbackError("invalid_url") from None
        host = hostname(parsed.hostname or "")
        if (parsed.scheme != "https" or parsed.netloc.lower() not in {host, host + ":443"}
                or parsed.path.startswith("//")):
            raise CallbackError("invalid_url")
        target = (parsed.path or "/") + ("?" + parsed.query if "?" in value else "")
        return cls(host, target)

    def require_host(self, allowed_host: str | None) -> None:
        """Parsing alone is never authorization to connect."""
        if allowed_host is None:
            raise CallbackError("host_not_configured")
        if self.host != allowed_host:
            raise CallbackError("host_denied")


def decode_secret(secret: str) -> bytes:
    if not secret.startswith("whsec_") or len(secret) > MAX_SECRET:
        raise CallbackError("invalid_secret")
    try:
        key = base64.b64decode(secret[6:], validate=True)
    except (binascii.Error, ValueError):
        raise CallbackError("invalid_secret") from None
    if not 24 <= len(key) <= 64:
        raise CallbackError("invalid_secret")
    return key


@dataclass(frozen=True, slots=True)
class Message:
    subscription: str
    event_id: str
    body: bytes = field(repr=False)

    def headers(self, keys: tuple[bytes, ...]) -> dict[str, str]:
        stamp = str(int(time.time()))
        signed = self.event_id.encode() + b"." + stamp.encode() + b"." + self.body
        versions = [
            "v1," + base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
            for key in keys
        ]
        return {
            "webhook-id": self.event_id,
            "webhook-timestamp": stamp,
            "webhook-signature": " ".join(versions),
            "X-MCP-Subscription-Id": self.subscription,
            "Content-Type": "application/json",
            "Connection": "close",
        }


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return not any(ip in net for net in _SPECIAL_V4)
    return ip in _GLOBAL_V6 and not ip.scope_id and not any(ip in net for net in _SPECIAL_V6)


def _resolve(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Fail closed on mixed DNS answers; bound both waiting time and pending lookups."""
    pending: SimpleQueue[list[str] | None] = SimpleQueue()
    if not _DNS_SLOTS.acquire(blocking=False):
        raise CallbackError("dns_busy")

    def lookup() -> None:
        try:
            answers = socket.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM)
            pending.put([answer[4][0] for answer in answers])
        except OSError:
            pending.put(None)
        finally:
            _DNS_SLOTS.release()

    try:
        threading.Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise CallbackError("dns_busy") from None
    try:
        answers = pending.get(timeout=_DNS_SECONDS)
    except Empty:
        raise CallbackError("timeout") from None
    if answers is None:
        raise CallbackError("dns_error")
    try:
        ips = {ipaddress.ip_address(answer) for answer in answers}
    except ValueError:
        raise CallbackError("callback_address_denied") from None
    if not ips or not all(_public(ip) for ip in ips):
        raise CallbackError("callback_address_denied")
    return min(ips, key=lambda ip: (ip.version, int(ip)))


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        return  # The timer can race completion or a failed connect.


def _post(callback: Callback, request: Message, keys: tuple[bytes, ...], *,
          before_send: Callable[[], bool] | None = None) -> tuple[int, bytes]:
    try:
        callback.require_host(allowed_host())
        ip = _resolve(callback.host)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_default_certs()
        family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        with socket.socket(family, socket.SOCK_STREAM) as raw, raw.dup() as watchdog:
            deadline = time.monotonic() + _HTTPS_SECONDS
            raw.settimeout(_HTTPS_SECONDS)
            raw.connect((str(ip), 443))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CallbackError("timeout")
            # The duplicate can interrupt trickle reads even after TLS takes the raw fd.
            timer = threading.Timer(remaining, _shutdown, (watchdog,))
            timer.daemon = True
            timer.start()
            try:
                raw.settimeout(remaining)
                with context.wrap_socket(raw, server_hostname=callback.host) as tls:
                    # Use only the pinned connection; this client must never reconnect.
                    with closing(http.client.HTTPConnection(callback.host, 80)) as connection:
                        connection.sock = tls
                        connection.auto_open = False
                        callback.require_host(allowed_host())
                        if time.monotonic() >= deadline:
                            raise CallbackError("timeout")
                        if before_send is not None and not before_send():
                            return 0, b""
                        headers = {**request.headers(keys), "Host": callback.host}
                        connection.request("POST", callback.target, request.body, headers)
                        if before_send is None:
                            subscription_stage("challenge_sent")
                        with connection.getresponse() as response:
                            if before_send is None:
                                subscription_stage("challenge_response", http_status=response.status)
                            if before_send is None and 200 <= response.status < 300:
                                if response.length is not None and response.length > _RESPONSE_BYTES:
                                    raise CallbackError("challenge_failed")
                                body = response.read(_RESPONSE_BYTES + 1)
                                if len(body) > _RESPONSE_BYTES:
                                    raise CallbackError("challenge_failed")
                                return response.status, body
                            return response.status, b""
            finally:
                timer.cancel()
                timer.join()
    except TimeoutError:
        raise CallbackError("timeout") from None
    except ssl.SSLError:
        raise CallbackError("tls_error") from None
    except OSError:
        raise CallbackError("connection_refused") from None
    except (http.client.HTTPException, RuntimeError, ValueError):
        raise CallbackError("invalid_callback_response") from None


def verify(callback: Callback, subscription: str, key: bytes) -> None:
    challenge = secrets.token_urlsafe(24)
    body = json.dumps({"type": "verification", "challenge": challenge}, separators=(",", ":")).encode()
    request = Message(subscription, "verify_" + secrets.token_urlsafe(18), body)
    status, response = _post(callback, request, (key,))
    if status >= 500:
        raise CallbackError("http_5xx")
    if 400 <= status < 500:
        raise CallbackError("http_4xx")
    if not 200 <= status < 300:
        raise CallbackError("challenge_failed")
    try:
        value = json.loads(response)
    except (ValueError, RecursionError):
        raise CallbackError("challenge_failed") from None
    echo = value.get("challenge") if isinstance(value, dict) else None
    if (not isinstance(echo, str) or len(echo) != len(challenge) or not echo.isascii()
            or not hmac.compare_digest(echo, challenge)):
        raise CallbackError("challenge_failed")
    subscription_stage("challenge_verified")


def deliver(callback: Callback, request: Message, keys: tuple[bytes, ...], *,
            before_send: Callable[[], bool]) -> int | None:
    """Return the observed HTTP status, or None if the claim prevented the POST."""
    status, _ = _post(callback, request, keys, before_send=before_send)
    if status:
        completion_response(status)
        return status
    return None

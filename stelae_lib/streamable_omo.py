"""Local stdio support for the opt-in OmO job tools."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol
from urllib.parse import urlsplit

import anyio
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from typing_extensions import Annotated

from stelae_lib.bundles import load_install_state
from stelae_lib.config_overlays import config_home, runtime_path
from stelae_lib.custom_tool_bundles import installed_tools

ROOT: Final = Path(__file__).resolve().parents[1]
SEND_TOOL: Final = "omo_send_brief"
SUBSCRIBE_TOOL: Final = "omo_subscribe_completion"
NEXT_TOOL: Final = "omo_next_completion"
CANCEL_TOOL: Final = "omo_cancel_queued"
INTERRUPT_TOOL: Final = "omo_interrupt_assistant"
JOB_RESULT_TOOL: Final = "omo_get_result"
FOLLOWUP_RESULT_TOOL: Final = "omo_get_followup_result"
MAX_SUBSCRIPTIONS: Final = 32
MAX_WAIT_SECONDS: Final = 25
SEND_TIMEOUT_SECONDS: Final = 25
MAX_RESULT_READ_TIMEOUT_SECONDS: Final = 8
ZERO_WAIT_SNAPSHOT_SECONDS: Final = 2
MAX_POLL_CONCURRENCY: Final = 4
TRANSIENT_RESULT_ERRORS: Final = frozenset(
    {"unknown_request", "unknown_workspace", "followup_not_found"}
)
TERMINAL_NONCOMPLETIONS: Final = frozenset(
    {"cancelled", "cleared", "expired", "not_confirmed", "refused"}
)


class SubscriptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    workspace: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    request_id: Annotated[
        str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{7,63}$")
    ]
    send_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None


class NextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    timeout_seconds: float = Field(default=MAX_WAIT_SECONDS, ge=0, le=MAX_WAIT_SECONDS)


@dataclass(frozen=True, slots=True)
class Subscription:
    workspace: str
    request_id: str
    send_id: str | None


@dataclass(frozen=True, slots=True)
class NativeSendDescriptor:
    description: str
    input_schema: dict[str, JsonValue]


class ProxyToolCaller(Protocol):
    """Call one already-visible tool through the existing proxy client."""

    def __call__(
        self,
        name: str,
        arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> Awaitable[dict[str, JsonValue]]: ...


class SubscriptionQueue:
    """Retain a bounded FIFO of exact local completion subscriptions."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str | None], Subscription] = {}
        self._next_lock = anyio.Lock()

    def clear(self) -> None:
        self._entries.clear()

    def subscribe(self, request: SubscriptionInput) -> dict[str, JsonValue]:
        key = (request.workspace, request.request_id, request.send_id)
        receipt: dict[str, JsonValue] = {
            "subscribed": True,
            "completion_delivery": "poll_same_stdio_session",
            "automatic_dispatch_retry": False,
            **_receipt_fields(request),
        }
        if key in self._entries:
            return {**receipt, "duplicate": True}
        if len(self._entries) >= MAX_SUBSCRIPTIONS:
            return {"error": "subscription_limit"}
        self._entries[key] = Subscription(*key)
        return {**receipt, "duplicate": False}

    async def next(
        self,
        request: NextInput,
        *,
        result_tool_name: str,
        followup_result_tool_name: str,
        call_tool: ProxyToolCaller,
    ) -> dict[str, JsonValue]:
        async with self._next_lock:
            if not self._entries:
                return {"error": "no_subscription"}

            deadline = time.monotonic() + request.timeout_seconds
            while True:
                entries = list(self._entries.items())
                receipts: list[dict[str, JsonValue] | None] = [None] * len(entries)
                remaining = deadline - time.monotonic()
                sweep_budget = (
                    ZERO_WAIT_SNAPSHOT_SECONDS
                    if request.timeout_seconds == 0
                    else min(MAX_RESULT_READ_TIMEOUT_SECONDS, remaining)
                )
                limiter = anyio.CapacityLimiter(MAX_POLL_CONCURRENCY)

                async def read(index: int, subscription: Subscription) -> None:
                    tool_name = (
                        followup_result_tool_name
                        if subscription.send_id
                        else result_tool_name
                    )
                    arguments: dict[str, str] = {
                        "workspace": subscription.workspace,
                        "request_id": subscription.request_id,
                    }
                    if subscription.send_id:
                        arguments["send_id"] = subscription.send_id
                    try:
                        async with limiter:
                            result = await call_tool(
                                tool_name,
                                arguments,
                                read_timeout=sweep_budget,
                            )
                    except (OSError, RuntimeError, TimeoutError):
                        receipts[index] = {"error": "completion_result_unavailable"}
                    else:
                        receipts[index] = _structured_result(result)

                try:
                    with anyio.fail_after(sweep_budget):
                        async with anyio.create_task_group() as group:
                            for index, (_key, subscription) in enumerate(entries):
                                group.start_soon(read, index, subscription)
                except TimeoutError:
                    pass

                for index, (key, subscription) in enumerate(entries):
                    receipt = receipts[index] or {
                        "error": "completion_result_unavailable"
                    }
                    status = receipt.get("status")
                    if isinstance(status, str) and status in {"complete", "failed"}:
                        self._entries.pop(key, None)
                        return _completion_event(subscription, receipt)
                    if isinstance(status, str) and status in TERMINAL_NONCOMPLETIONS:
                        self._entries.pop(key, None)
                        return {
                            **receipt,
                            **_receipt_fields(
                                SubscriptionInput(
                                    workspace=subscription.workspace,
                                    request_id=subscription.request_id,
                                    send_id=subscription.send_id,
                                )
                            ),
                        }
                    error = receipt.get("error")
                    if isinstance(error, str) and error in TRANSIENT_RESULT_ERRORS:
                        continue
                    if isinstance(error, str):
                        continue

                remaining = deadline - time.monotonic()
                if remaining <= 0 or request.timeout_seconds == 0:
                    return {"timed_out": True, "pending_count": len(self._entries)}
                await anyio.sleep(min(0.25, remaining))


def installed_send_descriptor() -> NativeSendDescriptor | None:
    """Read the exact opted-in native send descriptor unless it is shadowed."""
    home = config_home()
    if not load_install_state(config_base=home).has("bundle:omo:jobs"):
        return None

    custom_path = Path(
        os.getenv("STELAE_CUSTOM_TOOLS_CONFIG") or home / "custom_tools.json"
    )
    if custom_path.exists():
        custom = TypeAdapter(dict[str, JsonValue]).validate_json(custom_path.read_bytes())
        entries = custom.get("tools")
        if isinstance(entries, list) and any(
            isinstance(entry, dict) and entry.get("name") == SEND_TOOL
            for entry in entries
        ):
            return None

    variables = {"STELAE_DIR": str(ROOT), "PYTHON": sys.executable}
    for entry in installed_tools(home, variables):
        if entry.get("name") != SEND_TOOL:
            continue
        if (
            entry.get("command") == sys.executable
            and entry.get("args")
            == ["-E", str(ROOT / "scripts/omo_jobs.py"), "tool", "send"]
            and entry.get("timeout") == SEND_TIMEOUT_SECONDS
        ):
            description = entry.get("description")
            schema = entry.get("inputSchema")
            if isinstance(description, str) and isinstance(schema, dict):
                return NativeSendDescriptor(
                    description=description,
                    input_schema=schema,
                )
    return None


def is_local_proxy_base(base: str) -> bool:
    """Accept only an unauthenticated loopback proxy origin."""
    try:
        if not isinstance(base, str):
            return False
        parsed = urlsplit(base)
        port = parsed.port
    except (TypeError, ValueError):
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.hostname is None
        or (port is not None and not 1 <= port <= 65_535)
    ):
        return False
    hostname = parsed.hostname.lower()
    if hostname == "localhost":
        return True
    from ipaddress import ip_address
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


async def send_local(arguments: dict[str, JsonValue], *, operation: str = "send") -> dict[str, JsonValue]:
    """Run the installed job CLI with its trusted local-origin option."""
    payload = json.dumps(arguments, ensure_ascii=True).encode("utf-8")
    command = [
        sys.executable,
        "-E",
        str(ROOT / "scripts/omo_jobs.py"),
        "--local-origin",
        "tool",
        operation,
    ]

    def run() -> dict[str, JsonValue]:
        try:
            result = subprocess.run(
                command,
                env=local_job_environment(),
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=SEND_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            return {"error": "local_operation_failed_do_not_redispatch"}
        if result.returncode:
            return {"error": "local_operation_failed_do_not_redispatch"}
        try:
            decoded = TypeAdapter(dict[str, JsonValue]).validate_json(result.stdout)
        except (UnicodeDecodeError, ValidationError):
            return {"error": "local_operation_failed_do_not_redispatch"}
        return decoded

    return await anyio.to_thread.run_sync(run)


def local_job_environment() -> dict[str, str]:
    """Use the same configured worker homes as the proxy's custom tool process."""
    environment = os.environ.copy()
    config = Path(environment.get("PROXY_CONFIG") or runtime_path("proxy.json"))
    try:
        payload = json.loads(config.read_bytes())
    except FileNotFoundError:
        return environment
    custom = payload["mcpServers"]["custom"].get("env", {})
    for key in (
        "STELAE_CONFIG_HOME", "STELAE_STATE_HOME", "STELAE_OMO_JOB_HOME", "STELAE_OMO_JOB_STATE_HOME",
    ):
        if key in custom:
            value = custom[key]
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError(f"invalid worker home setting: {key}")
            environment[key] = value
        elif key.startswith("STELAE_OMO_JOB_"):
            environment.pop(key, None)
    return environment


def _receipt_fields(request: SubscriptionInput) -> dict[str, JsonValue]:
    fields: dict[str, JsonValue] = {"workspace": request.workspace, "request_id": request.request_id}
    if request.send_id is not None:
        fields["send_id"] = request.send_id
    return fields


def _structured_result(result: dict[str, JsonValue]) -> dict[str, JsonValue]:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    return {"error": "completion_result_unavailable"}


def _completion_event(
    subscription: Subscription,
    receipt: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    arguments: dict[str, JsonValue] = {
        "workspace": subscription.workspace,
        "request_id": subscription.request_id,
    }
    if subscription.send_id is not None:
        arguments["send_id"] = subscription.send_id
    if isinstance(receipt.get("title"), str):
        arguments["title"] = receipt["title"]
    return {
        "name": "omo.job_finished",
        "arguments": arguments,
        "result": receipt,
        "duplicate": False,
    }

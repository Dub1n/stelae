"""Expose the optional OmO jobs as local additions to the stdio bridge."""

from __future__ import annotations

from mcp import types
from pydantic import JsonValue

from stelae_lib.streamable_omo import (
    CANCEL_TOOL,
    FOLLOWUP_RESULT_TOOL,
    JOB_RESULT_TOOL,
    INTERRUPT_TOOL,
    NEXT_TOOL,
    SEND_TOOL,
    SUBSCRIBE_TOOL,
    NextInput,
    ProxyToolCaller,
    SubscriptionInput,
    SubscriptionQueue,
    NativeSendDescriptor,
    installed_send_descriptor,
    is_local_proxy_base,
    send_local,
)


class LocalOmoBridge:
    """Attach local tools to one stdio connection and route their calls."""

    def __init__(self) -> None:
        self._session_id: int | None = None
        self._enabled = False
        self._send_name = SEND_TOOL
        self._result_prefix = "custom__"
        self._local_names: frozenset[str] = frozenset()
        self._subscriptions = SubscriptionQueue()

    def catalog(
        self,
        tools: list[types.Tool],
        *,
        session_id: int | None,
        stdio: bool,
        proxy_base: str,
    ) -> list[types.Tool]:
        if not stdio:
            self._enabled = False
            self._local_names = frozenset()
            return tools
        self._local_names = frozenset()
        if session_id != self._session_id:
            self._session_id = session_id
            self._subscriptions.clear()
        native = None
        try:
            native = installed_send_descriptor()
        except (OSError, ValueError, SystemExit):
            pass
        send_descriptor, prefix = _visible_native_send(tools, native)
        visible_names = {tool.name for tool in tools}
        self._enabled = (
            native is not None
            and is_local_proxy_base(proxy_base)
            and send_descriptor is not None
            and f"{prefix}{JOB_RESULT_TOOL}" in visible_names
            and f"{prefix}{FOLLOWUP_RESULT_TOOL}" in visible_names
        )
        if not self._enabled or send_descriptor is None:
            return tools
        self._send_name = send_descriptor.name
        self._result_prefix = prefix
        names = {tool.name for tool in tools}
        local_names: set[str] = set()
        for name in (SUBSCRIBE_TOOL, NEXT_TOOL, CANCEL_TOOL, INTERRUPT_TOOL):
            if name not in names:
                tools.append(_local_tool(name))
                local_names.add(name)
        self._local_names = frozenset(local_names)
        return tools

    async def call(
        self,
        name: str,
        arguments: dict[str, JsonValue],
        *,
        call_tool: ProxyToolCaller,
    ) -> dict[str, JsonValue] | None:
        if not self._enabled:
            return None
        if name == self._send_name:
            return await send_local(arguments)
        if name in self._local_names:
            if name == CANCEL_TOOL:
                return await send_local(arguments, operation="cancel-queued")
            if name == INTERRUPT_TOOL:
                return await send_local(arguments, operation="interrupt-assistant")
        if name == SUBSCRIBE_TOOL and name in self._local_names:
            try:
                request = SubscriptionInput.model_validate(arguments)
            except ValueError:
                return {"error": "invalid_arguments"}
            return self._subscriptions.subscribe(request)
        if name == NEXT_TOOL and name in self._local_names:
            try:
                request = NextInput.model_validate(arguments)
            except ValueError:
                return {"error": "invalid_arguments"}
            return await self._subscriptions.next(
                request,
                result_tool_name=self._result_tool_name(JOB_RESULT_TOOL),
                followup_result_tool_name=self._result_tool_name(FOLLOWUP_RESULT_TOOL),
                call_tool=call_tool,
            )
        return None

    def _result_tool_name(self, short_name: str) -> str:
        return f"{self._result_prefix}{short_name}"


def _visible_native_send(
    tools: list[types.Tool],
    native: NativeSendDescriptor | None,
) -> tuple[types.Tool | None, str]:
    if native is None:
        return None, ""
    for prefix in ("custom__", ""):
        descriptor = next(
            (tool for tool in tools if tool.name == f"{prefix}{SEND_TOOL}"),
            None,
        )
        if descriptor is not None and _matches_native_send(descriptor, native):
            return descriptor, prefix
    return None, ""


def _matches_native_send(
    descriptor: types.Tool,
    native: NativeSendDescriptor,
) -> bool:
    if descriptor.description != native.description:
        return False
    visible_schema = dict(descriptor.inputSchema)
    expected_schema = dict(native.input_schema)
    visible_schema.pop("additionalProperties", None)
    expected_schema.pop("additionalProperties", None)
    return visible_schema == expected_schema


def _local_tool(name: str) -> types.Tool:
    if name in {SUBSCRIBE_TOOL, CANCEL_TOOL, INTERRUPT_TOOL}:
        schema = {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "minLength": 1, "maxLength": 4096},
                "request_id": {
                    "type": "string",
                    "pattern": "^[a-zA-Z0-9][a-zA-Z0-9_-]{7,63}$",
                },
            },
            "required": ["workspace", "request_id"],
            "additionalProperties": False,
        }
        if name == SUBSCRIBE_TOOL:
            schema["properties"]["send_id"] = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
            description = (
                "Local stdio only. Subscribe to one exact OmO completion, optionally for a "
                "follow-up send ID. Use omo_next_completion on this connection. "
                "Does not approve, dispatch, or retry the ticket."
            )
        elif name == CANCEL_TOOL:
            description = (
                "Local stdio only, with owner opt-in. Cancel a queued OmO ticket by exact "
                "workspace and request ID. Does not stop running work or delete artifacts."
            )
        else:
            description = (
                "Local stdio only, with owner opt-in. Request assistant interruption for an exact "
                "OmO ticket. Refuses if the native active turn cannot be targeted safely; never closes a pane."
            )
    else:
        schema = {
            "type": "object",
            "properties": {
                "timeout_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 25,
                    "default": 25,
                }
            },
            "additionalProperties": False,
        }
        description = (
            "Wait up to 25 seconds for the next local completion subscription and "
            "return its bounded, redacted result receipt. A zero timeout performs "
            "one result snapshot bounded to two seconds."
        )
    annotations = None
    if name in {CANCEL_TOOL, INTERRUPT_TOOL}:
        annotations = types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True)
    return types.Tool(name=name, description=description, inputSchema=schema, annotations=annotations)

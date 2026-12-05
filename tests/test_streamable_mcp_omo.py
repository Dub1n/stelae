from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Iterator

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import JsonValue
from mcp import types

import scripts.stelae_streamable_mcp as bridge
import stelae_lib.streamable_omo_bridge as local_bridge
from stelae_lib.streamable_omo import (
    NativeSendDescriptor,
    NextInput,
    SubscriptionInput,
    SubscriptionQueue,
    installed_send_descriptor,
    is_local_proxy_base,
)
from stelae_lib.config_overlays import config_home

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_TOOLS = {"omo_subscribe_completion", "omo_next_completion",
                "omo_cancel_queued", "omo_interrupt_assistant"}


@contextmanager
def fixture_origin(
    config: Path, *, flat_names: bool = False, job_home: Path | None = None
) -> Iterator[tuple[str, list[str]]]:
    env = {
        "STELAE_CONFIG_HOME": str(config),
        "STELAE_STATE_HOME": str(config / "state"),
        "STELAE_CUSTOM_TOOLS_CONFIG": str(config / "custom_tools.json"),
    }
    if job_home is not None:
        env.update(STELAE_OMO_JOB_HOME=str(job_home), STELAE_OMO_JOB_STATE_HOME=str(job_home / "state"))
    template = json.loads(
        (config / "bundles/omo/custom_tools.template.json").read_text(encoding="utf-8")
    )
    descriptors = [
        {
            "name": tool["name"] if flat_names else f"custom__{tool['name']}",
            "description": tool.get("description"),
            "inputSchema": _visible_schema(tool, flat_names=flat_names),
        }
        for tool in template["tools"]
        if tool["name"]
        in {"omo_send_brief", "omo_get_result", "omo_get_followup_result"}
    ]
    calls: list[str] = []

    class Origin(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            if method == "tools/list":
                result = {"tools": descriptors}
            elif method == "tools/call":
                name = request["params"]["name"].rsplit("__", 1)[-1]
                calls.append(name)
                if name == "omo_send_brief":
                    result = {"structuredContent": {"source": "proxy"}, "content": []}
                else:
                    operation = {
                        "omo_get_result": "result",
                        "omo_get_followup_result": "followup-result",
                    }[name]
                    result = self._call_job(operation, request["params"]["arguments"])
            else:
                result = {}
            body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _call_job(
            self, operation: str, arguments: dict[str, JsonValue]
        ) -> dict[str, JsonValue]:
            command = [sys.executable, "-E", str(ROOT / "scripts/omo_jobs.py"), "tool", operation]
            result = subprocess.run(
                command,
                input=json.dumps(arguments).encode(),
                capture_output=True,
                check=True,
                cwd=ROOT,
                env={**os.environ, **env},
            )
            return {"structuredContent": json.loads(result.stdout), "content": []}

        def log_message(self, _format: str, *_args: str) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Origin)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def install_omo_fixture(config: Path) -> None:
    shutil.copytree(ROOT / "bundles/omo", config / "bundles/omo")
    (config / "bundle_installs.json").write_text(
        json.dumps({"schemaVersion": 1, "installs": {"bundle:omo:jobs": {}}}),
        encoding="utf-8",
    )
    (config / "custom_tools.json").write_text('{"tools":[]}', encoding="utf-8")
    (config / ".env").write_text(
        "\n".join(
            (
                f"STELAE_CONFIG_HOME={config}",
                f"STELAE_STATE_HOME={config / 'state'}",
                f"STELAE_CUSTOM_TOOLS_CONFIG={config / 'custom_tools.json'}",
                "",
            )
        ),
        encoding="utf-8",
    )


def test_installed_send_descriptor_matches_only_unshadowed_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    install_omo_fixture(config)
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(config))
    monkeypatch.setenv("STELAE_CUSTOM_TOOLS_CONFIG", str(config / "custom_tools.json"))
    config_home.cache_clear()
    try:
        assert installed_send_descriptor() is not None
        (config / "custom_tools.json").write_text(
            json.dumps({"tools": [{"name": "omo_send_brief"}]}),
            encoding="utf-8",
        )
        assert installed_send_descriptor() is None
    finally:
        config_home.cache_clear()


def _visible_schema(tool: dict[str, JsonValue], *, flat_names: bool) -> JsonValue:
    schema = tool.get("inputSchema", {"type": "object"})
    if flat_names and isinstance(schema, dict):
        schema = dict(schema)
        schema.pop("additionalProperties", None)
    return schema


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_stdio_routes_installed_send_locally_and_subscribes_via_proxy(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    install_omo_fixture(config)
    job_home = tmp_path / "separate-worker-home"
    job_home.mkdir()
    state = config / "state"
    state.mkdir()
    (state / "proxy.json").write_text(json.dumps({"mcpServers": {"custom": {"env": {
        "STELAE_OMO_JOB_HOME": str(job_home),
        "STELAE_OMO_JOB_STATE_HOME": str(job_home / "state"),
    }}}}), encoding="utf-8")

    with fixture_origin(config, flat_names=True, job_home=job_home) as (origin, calls):
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("STELAE_")
        }
        environment.update(
            STELAE_CONFIG_HOME=str(config),
            STELAE_STATE_HOME=str(config / "state"),
            STELAE_ENV_FILE=str(config / ".env"),
            STELAE_CUSTOM_TOOLS_CONFIG=str(config / "custom_tools.json"),
            STELAE_PROXY_BASE=origin,
            STELAE_STREAMABLE_TRANSPORT="stdio",
            STELAE_STREAMABLE_STDIO_LOG=str(tmp_path / "bridge.log"),
        )
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "scripts/stelae_streamable_mcp.py")],
            cwd=ROOT,
            env=environment,
        )
        async with stdio_client(params) as (receive, send), ClientSession(
            receive, send
        ) as session:
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert tools & BRIDGE_TOOLS == BRIDGE_TOOLS

            ticket = {"workspace": str(project), "request_id": "stdio-bridge-01"}
            submitted = await session.call_tool(
                "omo_send_brief",
                ticket | {"brief": "Local stdio submission."},
            )
            assert submitted.structuredContent == {
                "status": "queued",
                "duplicate": False,
                "request_id": ticket["request_id"],
                "dispatch_retry": "owner_approval_required",
                "automatic_dispatch_retry": False,
            }
            assert list((job_home / "state").rglob("mailbox.sqlite"))
            assert not list(state.rglob("mailbox.sqlite"))
            lookup = await session.call_tool("omo_get_result", ticket)
            assert lookup.structuredContent["status"] == "queued"
            assert lookup.structuredContent["request_id"] == ticket["request_id"]
            assert lookup.structuredContent["lifecycle"]["events"][0]["event"] == "ticket_queued"

            subscribed = await session.call_tool(
                "omo_subscribe_completion", ticket
            )
            assert subscribed.structuredContent == {
                "subscribed": True,
                "duplicate": False,
                "completion_delivery": "poll_same_stdio_session",
                "automatic_dispatch_retry": False,
                **ticket,
            }
            receipt = await session.call_tool(
                "omo_next_completion", {"timeout_seconds": 0}
            )
            assert receipt.structuredContent == {
                "timed_out": True,
                "pending_count": 1,
            }

            send_id = "a" * 32
            followup_subscription = await session.call_tool(
                "omo_subscribe_completion", ticket | {"send_id": send_id}
            )
            assert followup_subscription.structuredContent["subscribed"] is True
            followup_receipt = await session.call_tool(
                "omo_next_completion", {"timeout_seconds": 0}
            )
            assert followup_receipt.structuredContent == {
                "timed_out": True,
                "pending_count": 2,
            }
            denied = await session.call_tool("omo_cancel_queued", ticket)
            assert denied.structuredContent["error"] == "local_ticket_controls_disabled"
            policy = job_home / "omo-dispatch.json"
            policy.write_text(json.dumps({
                "profile_workspace": "unused", "herdr_session": "unused",
                "allow_local_ticket_controls": True,
            }))
            policy.chmod(0o600)
            cancelled = await session.call_tool("omo_cancel_queued", ticket)
            assert cancelled.structuredContent == {
                "status": "cancelled", "request_id": ticket["request_id"],
                "admitted": True, "completed": True, "duplicate": False,
            }
            duplicate = await session.call_tool("omo_cancel_queued", ticket)
            assert duplicate.structuredContent == cancelled.structuredContent | {"duplicate": True}
            terminal = await session.call_tool("omo_next_completion", {"timeout_seconds": 0})
            assert terminal.structuredContent["status"] == "cancelled"
        assert sorted(calls) == sorted(
            ["omo_get_result"] * 4 + ["omo_get_followup_result"] * 2
        )


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_public_http_transport_does_not_add_local_completion_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptors = [
        {
            "name": "custom__omo_send_brief",
            "description": "native send",
            "inputSchema": {"type": "object"},
        }
    ]

    async def fake_proxy_jsonrpc(method: str, params=None, *, read_timeout=None):
        if method == "tools/list":
            return {"tools": descriptors}
        return {}

    bridge._activate_proxy_handlers()
    monkeypatch.setattr(bridge, "_LOCAL_OMO_BRIDGE", local_bridge.LocalOmoBridge())
    monkeypatch.setattr(bridge, "TRANSPORT", "streamable-http")
    monkeypatch.setattr(bridge, "_proxy_jsonrpc", fake_proxy_jsonrpc)
    tools = await bridge.app.list_tools()

    assert {tool.name for tool in tools} == {"custom__omo_send_brief"}


def test_local_completion_subscriptions_have_a_fixed_capacity() -> None:
    queue = SubscriptionQueue()

    for number in range(32):
        response = queue.subscribe(
            SubscriptionInput(
                workspace="/workspace",
                request_id=f"request-{number:02d}",
            )
        )
        assert response["subscribed"] is True

    assert queue.subscribe(
        SubscriptionInput(workspace="/workspace", request_id="request-overflow")
    ) == {"error": "subscription_limit"}


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize(
    "transient_error",
    ["unknown_request", "unknown_workspace", "followup_not_found"],
)
async def test_transient_result_errors_keep_subscriptions(
    transient_error: str,
    tmp_path: Path,
) -> None:
    queue = SubscriptionQueue()
    send_id = "b" * 32 if transient_error == "followup_not_found" else None
    request = SubscriptionInput(
        workspace=str(tmp_path),
        request_id="pending-request-01",
        send_id=send_id,
    )
    queue.subscribe(request)
    calls = 0

    async def result_tool(
        name: str,
        _arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> dict[str, JsonValue]:
        nonlocal calls
        assert name == (
            "custom__omo_get_followup_result"
            if send_id is not None
            else "custom__omo_get_result"
        )
        calls += 1
        if calls == 1:
            return {"structuredContent": {"error": transient_error}}
        return {
            "structuredContent": {
                "status": "complete",
                "request_id": request.request_id,
                "output": "done",
            }
        }

    pending = await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    )
    assert pending == {"timed_out": True, "pending_count": 1}

    completed = await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    )
    assert completed["name"] == "omo.job_finished"
    expected_arguments: dict[str, JsonValue] = {
        "workspace": str(tmp_path),
        "request_id": request.request_id,
    }
    if send_id is not None:
        expected_arguments["send_id"] = send_id
    assert completed["arguments"] == expected_arguments


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_zero_timeout_uses_bounded_snapshot_and_failed_is_completion(
    tmp_path: Path,
) -> None:
    queue = SubscriptionQueue()
    ticket = SubscriptionInput(
        workspace=str(tmp_path),
        request_id="failed-request-01",
        send_id="f" * 32,
    )
    queue.subscribe(ticket)

    async def result_tool(
        _name: str,
        arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> dict[str, JsonValue]:
        assert arguments["send_id"] == "f" * 32
        assert 1 <= read_timeout <= 2
        return {
            "structuredContent": {
                "status": "failed",
                "error": "omo_run_failed",
                "request_id": ticket.request_id,
                "title": "Failed job",
                "output": "bounded result",
            }
        }

    event = await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    )
    assert event == {
        "name": "omo.job_finished",
        "arguments": {
            "workspace": str(tmp_path),
            "request_id": ticket.request_id,
            "send_id": "f" * 32,
            "title": "Failed job",
        },
        "result": {
            "status": "failed",
            "error": "omo_run_failed",
            "request_id": ticket.request_id,
            "title": "Failed job",
            "output": "bounded result",
        },
        "duplicate": False,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_next_completion_skips_older_running_subscription(
    tmp_path: Path,
) -> None:
    queue = SubscriptionQueue()
    queue.subscribe(
        SubscriptionInput(workspace=str(tmp_path), request_id="older-running-01")
    )
    queue.subscribe(
        SubscriptionInput(workspace=str(tmp_path), request_id="later-complete-01")
    )

    async def result_tool(
        _name: str,
        arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> dict[str, JsonValue]:
        request_id = arguments["request_id"]
        status = "running" if request_id == "older-running-01" else "complete"
        return {
            "structuredContent": {
                "status": status,
                "request_id": request_id,
            }
        }

    event = await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    )

    assert event["name"] == "omo.job_finished"
    assert event["arguments"] == {
        "workspace": str(tmp_path),
        "request_id": "later-complete-01",
    }
    assert event["result"]["request_id"] == "later-complete-01"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_concurrent_next_calls_claim_one_completion_once(
    tmp_path: Path,
) -> None:
    queue = SubscriptionQueue()
    ticket = SubscriptionInput(
        workspace=str(tmp_path), request_id="single-event-01"
    )
    queue.subscribe(ticket)
    results: list[dict[str, JsonValue]] = []

    async def result_tool(
        _name: str,
        _arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> dict[str, JsonValue]:
        await anyio.sleep(0.01)
        return {
            "structuredContent": {
                "status": "complete",
                "request_id": ticket.request_id,
            }
        }

    async def next_event() -> None:
        results.append(
            await queue.next(
                NextInput(timeout_seconds=0),
                result_tool_name="custom__omo_get_result",
                followup_result_tool_name="custom__omo_get_followup_result",
                call_tool=result_tool,
            )
        )

    async with anyio.create_task_group() as group:
        group.start_soon(next_event)
        group.start_soon(next_event)

    assert sum(result.get("name") == "omo.job_finished" for result in results) == 1
    assert {"error": "no_subscription"} in results


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_completion_polling_limits_parallel_result_reads(
    tmp_path: Path,
) -> None:
    queue = SubscriptionQueue()
    for number in range(8):
        queue.subscribe(
            SubscriptionInput(
                workspace=str(tmp_path),
                request_id=f"parallel-{number:02d}",
            )
        )
    active = 0
    peak = 0
    gate = anyio.Lock()

    async def result_tool(
        _name: str,
        _arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> dict[str, JsonValue]:
        nonlocal active, peak
        async with gate:
            active += 1
            peak = max(peak, active)
        await anyio.sleep(0.01)
        async with gate:
            active -= 1
        return {"structuredContent": {"status": "running"}}

    await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    )

    assert peak == 4


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_noncompletion_terminal_retires_without_fabricating_event(
    tmp_path: Path,
) -> None:
    queue = SubscriptionQueue()
    queue.subscribe(
        SubscriptionInput(workspace=str(tmp_path), request_id="expired-job-01")
    )

    async def result_tool(
        _name: str,
        _arguments: dict[str, str | bool],
        *,
        read_timeout: float,
    ) -> dict[str, JsonValue]:
        return {"structuredContent": {"status": "expired"}}

    outcome = await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    )

    assert outcome == {
        "status": "expired",
        "workspace": str(tmp_path),
        "request_id": "expired-job-01",
    }
    assert await queue.next(
        NextInput(timeout_seconds=0),
        result_tool_name="custom__omo_get_result",
        followup_result_tool_name="custom__omo_get_followup_result",
        call_tool=result_tool,
    ) == {"error": "no_subscription"}


@pytest.mark.parametrize(
    ("send_name", "proxy_base", "local_tools_expected"),
    [
        ("custom__omo_send_brief", "http://127.0.0.1:9090", True),
        ("omo_send_brief", "http://127.0.0.1:9090", True),
        ("other__omo_send_brief", "http://127.0.0.1:9090", False),
        ("omo_send_brief", "https://remote.example", False),
    ],
)
def test_local_routing_requires_native_namespace_and_loopback_proxy(
    monkeypatch: pytest.MonkeyPatch,
    send_name: str,
    proxy_base: str,
    local_tools_expected: bool,
) -> None:
    monkeypatch.setattr(
        local_bridge,
        "installed_send_descriptor",
        lambda: NativeSendDescriptor(
            description="native send",
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        ),
    )
    prefix = "custom__" if send_name.startswith("custom__") else (
        "other__" if send_name.startswith("other__") else ""
    )
    tools = [
        types.Tool(
            name=send_name,
            description="native send",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(name=f"{prefix}omo_get_result", inputSchema={"type": "object"}),
        types.Tool(
            name=f"{prefix}omo_get_followup_result",
            inputSchema={"type": "object"},
        ),
    ]

    listed = local_bridge.LocalOmoBridge().catalog(
        tools,
        session_id=1,
        stdio=True,
        proxy_base=proxy_base,
    )

    assert (BRIDGE_TOOLS <= {tool.name for tool in listed}) is local_tools_expected


def test_local_proxy_allowlist_rejects_invalid_hosts_and_ports() -> None:
    assert is_local_proxy_base("http://127.0.0.1:9090")
    assert not is_local_proxy_base("http://127.0.0.1:70000")
    assert not is_local_proxy_base("http://example.invalid")
    assert not is_local_proxy_base("http://user@localhost")


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_stdio_preserves_custom_send_override(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    install_omo_fixture(config)
    custom = {
        "tools": [
            {
                "name": "omo_send_brief",
                "command": sys.executable,
                "args": ["-c", "print('{\"source\":\"custom\"}')"],
                "inputSchema": {"type": "object"},
            }
        ]
    }
    (config / "custom_tools.json").write_text(json.dumps(custom), encoding="utf-8")

    with fixture_origin(config, flat_names=True) as (origin, calls):
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("STELAE_")
        }
        environment.update(
            STELAE_CONFIG_HOME=str(config),
            STELAE_STATE_HOME=str(config / "state"),
            STELAE_ENV_FILE=str(config / ".env"),
            STELAE_CUSTOM_TOOLS_CONFIG=str(config / "custom_tools.json"),
            STELAE_PROXY_BASE=origin,
            STELAE_STREAMABLE_TRANSPORT="stdio",
            STELAE_STREAMABLE_STDIO_LOG=str(tmp_path / "bridge.log"),
        )
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "scripts/stelae_streamable_mcp.py")],
            cwd=ROOT,
            env=environment,
        )
        async with stdio_client(params) as (receive, send), ClientSession(
            receive, send
        ) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert names == {
                "omo_send_brief",
                "omo_get_result",
                "omo_get_followup_result",
            }
            response = await session.call_tool(
                "omo_send_brief",
                {
                    "workspace": str(tmp_path),
                    "request_id": "custom-override-01",
                    "brief": "Use explicit override.",
                },
            )
            assert response.structuredContent == {"source": "proxy"}
        assert calls == ["omo_send_brief"]

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from stelae_lib.catalog.store import load_catalog_store

ROOT = Path(__file__).resolve().parents[1]
OMO_TOOLS = {
    "omo_health", "omo_send_brief", "omo_get_result", "omo_wait", "omo_ack_completion",
    "omo_send_followup", "omo_get_followup_result",
}


@asynccontextmanager
async def custom_mcp(config: Path, cwd: Path) -> AsyncIterator[ClientSession]:
    params = StdioServerParameters(
        command=sys.executable, args=[str(ROOT / "scripts/custom_tools_server.py")],
        cwd=cwd,
        env={
            "STELAE_CONFIG_HOME": str(config),
            "STELAE_STATE_HOME": str(config / "state"),
            "STELAE_CUSTOM_TOOLS_CONFIG": str(config / "custom_tools.json"),
        },
    )
    async with stdio_client(params) as (receive, send), ClientSession(receive, send) as session:
        await session.initialize()
        yield session


def install_omo(config: Path) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("STELAE_")}
    env.update(STELAE_CONFIG_HOME=str(config), STELAE_STATE_HOME=str(config / "state"))
    (config / ".env").touch()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/install_stelae_bundle.py"), "--bundle", "bundles/omo", "--no-restart"],
        cwd=config, env=env, check=False, timeout=30, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def test_events_command_returns_callback_refusal_as_json_rpc_not_process_failure(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    allowlist = tmp_path / "omo-events-callback-host"
    allowlist.write_text("allowed.invalid\n", encoding="ascii")
    allowlist.chmod(0o600)
    env = {key: value for key, value in os.environ.items() if not key.startswith("STELAE_")}
    env.update(STELAE_CONFIG_HOME=str(tmp_path), STELAE_STATE_HOME=str(state))
    subprocess.run(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; from stelae_lib.omo_jobs.directories import profile; "
         "profile(Path(sys.argv[1]), create=True)", str(project)],
        cwd=ROOT, env=env, check=True, timeout=5,
    )
    request = {"jsonrpc": "2.0", "id": 1, "method": "events/subscribe", "params": {
        "name": "omo.job_finished", "arguments": {"workspace": str(project)},
        "delivery": {"mode": "webhook", "url": "https://denied.invalid/callback",
                     "secret": "whsec_" + base64.b64encode(b"x" * 32).decode("ascii")},
    }}
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/omo_jobs.py"), "events"], env=env,
        input=json.dumps(request), check=False, timeout=5, capture_output=True, text=True,
    )
    assert json.loads(result.stdout)["error"] == {
        "code": -32015, "message": "CallbackEndpointError", "data": {"reason": "host_denied"},
    }
    assert result.returncode == 0, "the proxy discards stdout when the command exits nonzero"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_omo_bundle_install_enables_native_tools_without_editing_user_config(tmp_path: Path) -> None:
    config = tmp_path / "Stelae config"
    config.mkdir()
    project = tmp_path / "Advisory project"
    project.mkdir()
    async with custom_mcp(config, tmp_path) as session:
        before = {tool.name for tool in (await session.list_tools()).tools}
    assert not before & OMO_TOOLS
    custom_file = config / "custom_tools.json"
    user_config = custom_file.read_bytes()

    install_omo(config)

    assert custom_file.read_bytes() == user_config
    installed = json.loads((config / "bundle_installs.json").read_text(encoding="utf-8"))
    assert "bundle:omo:jobs" in installed["installs"]
    overrides = load_catalog_store(config_base=config).tool_overrides["servers"]["custom"]["tools"]
    assert overrides["omo_send_brief"]["annotations"]["idempotentHint"] is True
    ticket = {"workspace": str(project), "request_id": "bundle-test-01"}
    async with custom_mcp(config, tmp_path) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert set(tools) == before | OMO_TOOLS
        trust_option = tools["omo_send_brief"].inputSchema["properties"]["no_approve"]
        assert trust_option["type"] == "boolean" and trust_option["default"] is False
        preset_option = tools["omo_send_brief"].inputSchema["properties"]["auto_permission_preset"]
        assert preset_option["type"] == "boolean" and preset_option["default"] is False
        assert tools["omo_wait"].inputSchema["properties"]["timeout_seconds"]["maximum"] == 90
        assert tools["omo_send_followup"].inputSchema["properties"]["mode"]["default"] == "normal"
        followup = await session.call_tool("omo_send_followup", ticket | {"message": "fixture"})
        assert not followup.isError and followup.structuredContent == {"error": "followup_owner_dispatch_required"}
        followup_result = await session.call_tool("omo_get_followup_result", ticket | {"send_id": "1" * 32})
        assert not followup_result.isError and followup_result.structuredContent == {"error": "followup_not_found"}
        health = await session.call_tool("omo_health")
        assert not health.isError and health.structuredContent["approval"] == "coordinator"
        brief = {"brief": "Harmless advisory fixture.", **ticket}
        result = await session.call_tool("omo_send_brief", brief)
        assert not result.isError and result.structuredContent == {
            "status": "queued", "duplicate": False, "request_id": ticket["request_id"],
            "dispatch_retry": "owner_approval_required", "automatic_dispatch_retry": False,
        }
        retry = await session.call_tool("omo_send_brief", brief)
        assert retry.structuredContent == result.structuredContent | {"duplicate": True}
        conflict = await session.call_tool("omo_send_brief", brief | {"brief": "Changed advisory text."})
        assert conflict.structuredContent == {"error": "request_conflict"}
        conflict = await session.call_tool("omo_send_brief", brief | {"no_approve": True})
        assert conflict.structuredContent == {"error": "request_conflict"}
        retry = await session.call_tool("omo_send_brief", brief | {"auto_permission_preset": False})
        assert retry.structuredContent == result.structuredContent | {"duplicate": True}
        conflict = await session.call_tool("omo_send_brief", brief | {"auto_permission_preset": True})
        assert conflict.structuredContent == {"error": "request_conflict"}
        status = await session.call_tool("omo_wait", ticket | {"timeout_seconds": 0})
        assert status.structuredContent["status"] == "queued"
        assert status.structuredContent["timed_out"] is True and status.structuredContent["cursor"]

    shutil.rmtree(config / "bundles/omo")
    async with custom_mcp(config, tmp_path) as session:
        assert {tool.name for tool in (await session.list_tools()).tools} == before
    assert list((config / "state").rglob("mailbox.sqlite")), "removing the bundle must not delete jobs"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_assignment_titles_resolve_only_inside_the_workspace_and_exact_ids_win(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    install_omo(config)
    workspace = {"workspace": str(tmp_path)}
    first = {"request_id": "assignment-01", "title": "Y · Pollack two-sided rough AP"}
    second = {"request_id": "assignment-02", "title": first["request_id"]}
    queued = {"status": "queued", "dispatch_retry": "owner_approval_required",
              "automatic_dispatch_retry": False}
    async with custom_mcp(config, tmp_path) as session:
        async def call(tool_name: str, **fields: str | int) -> dict:
            response = await session.call_tool(tool_name, workspace | fields)
            assert not response.isError and response.structuredContent is not None, response.content
            return response.structuredContent

        for assignment in (first, second):
            receipt = await call("omo_send_brief", **assignment, brief="Review the test results.")
            assert receipt == assignment | queued | {"duplicate": False}
        retry = await call("omo_send_brief", request_id=first["request_id"], title="Do not rename",
                           brief="Review the test results.")
        assert retry == first | queued | {"duplicate": True}
        for selector in (
            {"title": first["title"]}, {"title": first["request_id"]},
        ):
            status = await call("omo_get_result", **selector)
            assert {key: status[key] for key in (*first, "status")} == first | {"status": "queued"}
        selected = await call("omo_get_result", request_id=second["request_id"], title=first["title"])
        assert {key: selected[key] for key in (*second, "status")} == second | {"status": "queued"}
        wait = await call("omo_wait", title=first["title"], timeout_seconds=0)
        assert (wait["title"], wait["request_id"], wait["status"]) == (first["title"], first["request_id"], "queued")
        assert await call("omo_get_result", request_id="unknown-01", title=first["title"]) == {"error": "unknown_request"}
        await call("omo_send_brief", workspace=str(other), request_id="other-job-01", title=first["title"],
                   brief="Separate workspace.")
        selected = await call("omo_get_result", title=first["title"])
        assert {key: selected[key] for key in (*first, "status")} == first | {"status": "queued"}
        await call("omo_send_brief", request_id="assignment-03", title=first["title"], brief="Distinct assignment.")
        assert await call("omo_get_result", title=first["title"]) == {"error": "ambiguous_title"}
        selected = await call("omo_get_result", request_id=first["request_id"])
        assert {key: selected[key] for key in (*first, "status")} == first | {"status": "queued"}


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_installed_bundle_preserves_explicit_local_tool_by_name(tmp_path: Path) -> None:
    config = tmp_path
    local_health = {
        "name": "omo_health",
        "command": sys.executable,
        "args": ["-c", "print('{\"status\":\"local-override\"}')"],
        "inputSchema": {"type": "object", "properties": {}},
    }
    local = config / "custom_tools.json"
    local.write_text(json.dumps({"tools": [local_health]}), encoding="utf-8")
    install_omo(config)

    async with custom_mcp(config, tmp_path) as session:
        result = await session.call_tool("omo_health")
        assert result.structuredContent == {"status": "local-override"}


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_direct_submit_uses_owner_policy_and_never_relaunches_a_duplicate(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    install_omo(config)
    policy = config / "omo-dispatch.json"
    policy.write_text(json.dumps({
        "herdr_session": "test-not-running",
        "herdr_workspace": "OmO fixture",
        "profile_workspace": str(tmp_path / "missing-private-profile"),
    }), encoding="utf-8")
    policy.chmod(0o644)
    brief = {"workspace": str(project), "request_id": "direct-test-01", "brief": "Harmless direct run."}
    async with custom_mcp(config, tmp_path) as session:
        unsafe = await session.call_tool("omo_send_brief", brief)
        assert unsafe.structuredContent == {"error": "unsafe_direct_dispatch_policy"}
        assert not list((config / "state").rglob("mailbox.sqlite"))

        policy.chmod(0o600)
        first = (await session.call_tool("omo_send_brief", brief)).structuredContent
        assert first["status"] == "queued" and first["duplicate"] is False
        assert first.get("error"), "a missing local profile must stop the automatic launch"
        retry = (await session.call_tool("omo_send_brief", brief)).structuredContent
        assert retry == first | {"duplicate": True}
        changed = await session.call_tool("omo_send_brief", brief | {"no_tools": True})
        assert changed.structuredContent == {"error": "request_conflict"}

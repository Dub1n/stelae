import importlib
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import stelae_lib.config_overlays as config_overlays
from stelae_lib.catalog_defaults import DEFAULT_CUSTOM_TOOLS


def _reload_server(monkeypatch: pytest.MonkeyPatch, config_home: Path) -> object:
    monkeypatch.setenv("STELAE_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("STELAE_STATE_HOME", str(config_home / ".state"))
    existing = os.getenv("STELAE_CUSTOM_TOOLS_CONFIG")
    default_path = config_home / "custom_tools.json"
    if not existing or not str(existing).startswith(str(config_home)):
        monkeypatch.setenv("STELAE_CUSTOM_TOOLS_CONFIG", str(default_path))
    config_overlays.config_home.cache_clear()
    config_overlays.state_home.cache_clear()
    sys.modules.pop("scripts.custom_tools_server", None)
    return importlib.import_module("scripts.custom_tools_server")


def test_seeds_config_home_with_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_home = tmp_path / "config-home"
    server = _reload_server(monkeypatch, config_home)
    config_path = server._config_path()
    assert config_path == config_home / "custom_tools.json"
    assert config_path.exists()
    assert json.loads(config_path.read_text(encoding="utf-8")) == DEFAULT_CUSTOM_TOOLS


def test_migrates_legacy_local_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_home = tmp_path / "config-home"
    legacy = config_home / "custom_tools.local.json"
    payload = {"tools": [{"name": "ping", "description": "Ping", "command": "echo"}]}
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps(payload), encoding="utf-8")
    server = _reload_server(monkeypatch, config_home)
    config_path = server._config_path()
    assert config_path.read_text(encoding="utf-8") == legacy.read_text(encoding="utf-8")


def test_env_override_respected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_home = tmp_path / "config-home"
    custom_path = config_home / "custom.json"
    payload = {"tools": [{"name": "hello", "description": "Hello", "command": "echo"}]}
    custom_path.parent.mkdir(parents=True, exist_ok=True)
    custom_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("STELAE_CUSTOM_TOOLS_CONFIG", str(custom_path))
    server = _reload_server(monkeypatch, config_home)
    config_path = server._config_path()
    assert config_path == custom_path
    loaded_path, specs = server._load_specs()
    assert loaded_path == custom_path
    assert len(specs) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_custom_schema_forwards_flat_arguments_over_mcp(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    path = tmp_path / "custom_tools.json"
    path.write_text(json.dumps({"tools": [{
        "name": "inspect_payload",
        "command": sys.executable,
        "args": [
            "-c",
            "import json, os, sys; "
            "json.dump({'received': json.load(sys.stdin), "
            "'argument_env_present': 'STELAE_TOOL_ARGS' in os.environ}, sys.stdout)",
        ],
        "env": {"STELAE_TOOL_ARGS": "must not reach the command"},
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}, "request_id": {"type": "string"}},
            "required": ["workspace", "request_id"],
        },
    }]}), encoding="utf-8")
    params = StdioServerParameters(
        command=sys.executable, args=[str(root / "scripts" / "custom_tools_server.py")], cwd=tmp_path,
        env={"STELAE_CONFIG_HOME": str(tmp_path), "STELAE_STATE_HOME": str(tmp_path / ".state"),
             "STELAE_CUSTOM_TOOLS_CONFIG": str(path)},
    )
    async with stdio_client(params) as (receive, send), ClientSession(receive, send) as session:
        await session.initialize()
        tool = (await session.list_tools()).tools[0]
        arguments = {"workspace": "example", "request_id": "proof-123"}
        result = await session.call_tool(tool.name, arguments)
    assert set(tool.inputSchema["required"]) == {"workspace", "request_id"}
    assert not result.isError
    assert result.structuredContent == {"received": arguments, "argument_env_present": False}

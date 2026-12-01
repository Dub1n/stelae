import json
from pathlib import Path

import pytest

from scripts.populate_tool_overrides import _extract_servers, iter_stdio_servers, record_tool
from stelae_lib.integrator.tool_overrides import ToolOverridesStore


@pytest.mark.parametrize("reenable", [False, True])
def test_runtime_overrides_export_default_prompt_block_unless_reenabled(tmp_path: Path, reenable: bool) -> None:
    user = tmp_path / "tool_overrides.json"
    runtime = tmp_path / "runtime.json"
    schema = Path(__file__).resolve().parents[1] / "config" / "tool_overrides.schema.json"
    (tmp_path / schema.name).write_bytes(schema.read_bytes())
    overrides = {"sh": {"prompts": {"examples": {"enabled": True}}}} if reenable else {}
    user_content = json.dumps({"schemaVersion": 2, "master": {"tools": {}}, "servers": overrides})
    user.write_text(user_content, encoding="utf-8")

    ToolOverridesStore(user, runtime_path=runtime).export_runtime()

    exported = json.loads(runtime.read_text(encoding="utf-8"))
    assert exported["servers"]["sh"]["prompts"]["examples"]["enabled"] is reenable
    assert user.read_text(encoding="utf-8") == user_content


def test_overrides_store_sets_schema_once(tmp_path: Path):
    path = tmp_path / "overrides.json"
    store = ToolOverridesStore(path)
    schema = {"type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"]}

    assert store.ensure_schema("scrapling", "s_fetch_page", "outputSchema", schema)
    assert store.ensure_schema("scrapling", "s_fetch_page", "outputSchema", schema) is False

    store.write()
    reloaded = ToolOverridesStore(path)
    data = reloaded.snapshot()["servers"]["scrapling"]["tools"]["s_fetch_page"]
    assert data["outputSchema"]["required"] == ["result"]
    assert data["enabled"] is True


def test_record_tool_populates_global_block(tmp_path: Path):
    path = tmp_path / "overrides.json"
    store = ToolOverridesStore(path)
    payload = {
        "name": "fs.directory_tree",
        "outputSchema": {"type": "object", "properties": {"result": {"type": "string"}}},
    }

    assert record_tool(store, ("fs",), payload, ("outputSchema",))
    assert record_tool(store, ("fs",), payload, ("outputSchema",)) is False

    store.write()
    data = json.loads(path.read_text())
    assert data["servers"]["fs"]["tools"]["fs.directory_tree"]["outputSchema"]["type"] == "object"


def test_extract_servers_prefers_metadata():
    entry = {
        "name": "demo",
        "x-stelae": {"servers": ["scrapling", "docs"]},
        "serverName": "ignored",
    }
    servers = _extract_servers(entry)
    assert servers == ["scrapling", "docs", "ignored"]


def test_iter_stdio_servers_filters_non_stdio():
    config = {
        "mcpServers": {
            "fs": {"type": "stdio", "command": "fs-server"},
            "http_only": {"type": "http", "command": "noop"},
            "implicit_stdio": {"command": "rg-server"},
            "missing": {"type": "stdio"},
        }
    }
    servers = list(iter_stdio_servers(config))
    names = {name for name, _ in servers}
    assert names == {"fs", "implicit_stdio"}
    for _, entry in servers:
        assert entry["command"] in {"fs-server", "rg-server"}

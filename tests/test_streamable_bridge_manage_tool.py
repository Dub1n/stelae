import pytest

import scripts.stelae_streamable_mcp as bridge


@pytest.mark.anyio("asyncio")
async def test_manage_tool_is_not_advertised_when_absent_from_proxy_catalog(monkeypatch):
    async def fake_rpc(method, *_, **__):
        assert method == "tools/list"
        return {"tools": []}

    monkeypatch.setattr(bridge, "_proxy_jsonrpc", fake_rpc)

    tools = await bridge._proxy_list_tools(bridge.app)
    assert tools == []


@pytest.mark.anyio("asyncio")
async def test_manage_tool_detected_when_proxy_catalog_contains_entry(monkeypatch):
    async def fake_rpc(method, *_, **__):
        assert method == "tools/list"
        return {
            "tools": [
                {
                    "name": "manage_stelae",
                    "description": "Install/remove managed servers",
                    "inputSchema": {"type": "object"},
                }
            ]
        }

    monkeypatch.setattr(bridge, "_proxy_jsonrpc", fake_rpc)

    tools = await bridge._proxy_list_tools(bridge.app)
    names = [tool.name for tool in tools]
    assert names.count("manage_stelae") == 1


@pytest.mark.anyio("asyncio")
async def test_manage_tool_calls_always_short_circuit(monkeypatch):
    async def fake_manage(arguments):
        return ([bridge.types.TextContent(type="text", text="local")], {"result": arguments})

    async def fake_rpc(method, params=None, **__):
        assert method == "tools/call"
        return {"content": [{"type": "text", "text": "proxied"}]}

    monkeypatch.setattr(bridge, "_call_manage_tool", fake_manage)
    monkeypatch.setattr(bridge, "_proxy_jsonrpc", fake_rpc)

    content, metadata = await bridge._proxy_call_tool(bridge.app, "manage_stelae", {"operation": "list_discovered_servers"})
    assert metadata["result"]["operation"] == "list_discovered_servers"
    assert content[0].text == "local"

    content, metadata = await bridge._proxy_call_tool(bridge.app, "manage_stelae", {"operation": "discover_servers"})
    assert metadata["result"]["operation"] == "discover_servers"
    assert content[0].text == "local"

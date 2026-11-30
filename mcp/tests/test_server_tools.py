from __future__ import annotations

import anyio

from service_hub_mcp.server import mcp

EXPECTED = {
    "hub_status",
    "list_services",
    "get_service",
    "list_ports",
    "find_available_ports",
    "list_orphans",
    "get_resources",
    "get_logs",
}


def test_registers_only_read_only_tools():
    tools = anyio.run(mcp.list_tools)
    names = {tool.name for tool in tools}
    assert names == EXPECTED


def test_available_ports_defaults_to_5xxxx_policy():
    tools = anyio.run(mcp.list_tools)
    tool = next(t for t in tools if t.name == "find_available_ports")
    props = tool.input_schema.get("properties", {})
    assert "port_range" in props
    assert props["port_range"].get("default") == "50000-59999"


def test_connection_error_is_returned_as_actionable_data(monkeypatch):
    from service_hub_mcp import server
    monkeypatch.setenv("HUB_URL", "http://127.0.0.1:1/api/v1")
    result = server.hub_status()
    assert "error" in result
    assert "Service Hub에 연결할 수 없습니다" in result["error"]
    assert "HUB_URL" in result["hint"]

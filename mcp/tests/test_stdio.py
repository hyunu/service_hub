from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import anyio

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        payload = json.dumps({"docker": {"connected": True}, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: Any) -> None:
        pass


async def _exercise(base: str) -> tuple[list[str], Any, Any]:
    env = {**os.environ, "HUB_URL": base}
    params = StdioServerParameters(command=str(ROOT / "run.sh"), env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            status = await session.call_tool("hub_status", {})
            ports = await session.call_tool("find_available_ports", {})
            return [t.name for t in tools.tools], status, ports


def test_stdio_server_lists_and_calls_tools():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/api/v1"
        names, status, ports = anyio.run(_exercise, base)
    finally:
        server.shutdown()
        thread.join(timeout=2)

    assert "hub_status" in names
    assert "find_available_ports" in names
    assert status.is_error is False
    assert ports.is_error is False
    # The default policy range must reach the API.
    text = " ".join(getattr(c, "text", "") for c in ports.content)
    assert "50000-59999" in text

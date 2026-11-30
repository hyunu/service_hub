from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from service_hub_mcp.client import DEFAULT_PORT_RANGE, HubClient, HubError


class Handler(BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, Any]] = {}
    requests: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 (stdlib name)
        type(self).requests.append(self.path)
        path = urlparse(self.path).path
        status, body = type(self).routes.get(path, (404, {"detail": "not found", "code": "nope"}))
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def hub():
    Handler.routes = {}
    Handler.requests = []
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}/api/v1"
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_status_and_service_reads(hub):
    _, base = hub
    Handler.routes = {
        "/api/v1/system/status": (200, {"docker": {"connected": True}}),
        "/api/v1/services/sherpa": (200, {"id": "sherpa"}),
        "/api/v1/services/sherpa/logs": (200, {"lines": ["ok"]}),
        "/api/v1/resources/host": (200, {"cpu": {"percent": 1.0}}),
        "/api/v1/orphans": (200, {"items": []}),
        "/api/v1/ports": (200, {"items": []}),
    }
    client = HubClient(base)

    assert client.status()["docker"]["connected"] is True
    assert client.service("sherpa")["id"] == "sherpa"
    assert client.logs("sherpa", tail=50)["lines"] == ["ok"]
    assert client.host_resources()["cpu"]["percent"] == 1.0
    assert client.orphans()["items"] == []
    assert client.ports()["items"] == []
    assert "/api/v1/services/sherpa/logs?tail=50" in Handler.requests


def test_service_filters_and_available_port_policy(hub):
    _, base = hub
    Handler.routes = {
        "/api/v1/services": (200, {"items": []}),
        "/api/v1/ports/available": (200, {"candidates": [50001]}),
    }
    client = HubClient(base)

    client.services(search="sherpa", status="running", category="web")
    assert "search=sherpa" in Handler.requests[-1]
    assert "status=running" in Handler.requests[-1]
    assert "category=web" in Handler.requests[-1]

    client.available_ports()
    query = parse_qs(urlparse(Handler.requests[-1]).query)
    assert query["range"] == [DEFAULT_PORT_RANGE]
    assert query["count"] == ["5"]
    assert query["protocol"] == ["tcp"]


def test_api_error_detail_and_code(hub):
    _, base = hub
    Handler.routes = {"/api/v1/services/missing": (404, {"detail": "없음", "code": "not_found"})}
    with pytest.raises(HubError) as exc:
        HubClient(base).service("missing")
    assert exc.value.status_code == 404
    assert "[not_found]" in str(exc.value)
    assert "없음" in str(exc.value)


def test_connection_failure_has_guidance():
    # Reserve then release a port to get a very likely closed local port.
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with pytest.raises(HubError) as exc:
        HubClient(f"http://127.0.0.1:{port}/api/v1", timeout=1).status()
    assert "Service Hub에 연결할 수 없습니다" in str(exc.value)
    assert "SSH 터널" in str(exc.value)


def test_invalid_inputs_are_rejected_before_http():
    client = HubClient("http://127.0.0.1:1/api/v1")
    with pytest.raises(HubError):
        client.available_ports(count=0)
    with pytest.raises(HubError):
        client.available_ports(protocol="sctp")
    with pytest.raises(HubError):
        client.available_ports(port_range="50000")
    with pytest.raises(HubError):
        client.logs("sherpa", tail=0)
    with pytest.raises(HubError):
        HubClient("ftp://example.com/api/v1")

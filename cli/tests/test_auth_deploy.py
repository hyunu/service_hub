"""CLI 로그인/세션/배포 명령 테스트 (stub HTTP server)."""
from __future__ import annotations

import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from hub_cli.main import main


class _Handler(BaseHTTPRequestHandler):
    routes: dict[tuple[str, str], tuple[int, dict]] = {}
    received: list[tuple[str, str, dict | None, dict]] = []

    def _respond(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = None
        if length:
            body = json.loads(self.rfile.read(length).decode())
        type(self).received.append((method, self.path, body, dict(self.headers)))
        code, payload = type(self).routes.get(
            (method, self.path), (404, {"detail": "not found", "code": "nf"}))
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if self.path == "/api/v1/auth/login":
            self.send_header("Set-Cookie",
                             "hub_session=token123; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._respond("GET")

    def do_POST(self):  # noqa: N802
        self._respond("POST")

    def log_message(self, *args):
        pass


@pytest.fixture()
def server(monkeypatch, tmp_path):
    _Handler.routes = {}
    _Handler.received = []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/api/v1"
    monkeypatch.setenv("HUB_URL", url)
    monkeypatch.setenv("HUB_SESSION_FILE", str(tmp_path / "session.json"))
    try:
        yield url, tmp_path / "session.json"
    finally:
        srv.shutdown()
        thread.join(timeout=2)


def test_login_saves_session_and_mutation_sends_csrf(server, monkeypatch):
    _, session_file = server
    _Handler.routes = {
        ("POST", "/api/v1/auth/login"): (200, {
            "ok": True, "username": "admin", "csrf_token": "csrf-123"}),
        ("POST", "/api/v1/deployments"): (202, {
            "deployment_id": "dep-1", "status": "queued", "service_id": "sherpa"}),
    }
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret-pass")

    main(["auth", "login", "--username", "admin", "--json"])

    saved = json.loads(session_file.read_text(encoding="utf-8"))
    assert saved["csrf"] == "csrf-123"
    assert saved["cookies"]["hub_session"] == "token123"
    assert stat.S_IMODE(session_file.stat().st_mode) == 0o600

    main(["deploy", "apply", "sherpa", "--yes", "--json"])
    method, path, body, headers = _Handler.received[-1]
    assert (method, path) == ("POST", "/api/v1/deployments")
    assert body == {"service_id": "sherpa", "confirmed": True}
    assert headers.get("X-CSRF-Token") == "csrf-123"
    assert "hub_session=token123" in (headers.get("Cookie") or "")


def test_apply_requires_explicit_yes(server):
    with pytest.raises(SystemExit) as exc:
        main(["deploy", "apply", "sherpa"])
    assert exc.value.code == 2


def test_deploy_logs_human_and_json(server, capsys):
    _Handler.routes = {
        ("GET", "/api/v1/deployments/dep-1/logs"): (200, {
            "lines": [{"ts": "2026-12-01T00:00:00+00:00",
                       "message": "[succeeded] verify: 실행 중 1개"}]}),
    }
    main(["deploy", "logs", "dep-1"])
    assert "verify" in capsys.readouterr().out

    main(["deploy", "logs", "dep-1", "--json"])
    assert json.loads(capsys.readouterr().out)["lines"][0]["message"].startswith("[succeeded]")


def test_deploy_plan_uses_server_default_path_unless_overridden(server, tmp_path, capsys):
    _Handler.routes = {
        ("POST", "/api/v1/deployments/plan"): (200, {
            "service_id": "sherpa", "result": "ready", "ready": True}),
    }
    service = tmp_path / "service.yaml"
    service.write_text("schema_version: 1\nservice: {id: sherpa}\n", encoding="utf-8")

    main(["deploy", "plan", str(service), "--json"])
    _, _, body, _ = _Handler.received[-1]
    assert "deployment_path" not in body
    assert body["service_definition"]["schema_version"] == 1
    assert json.loads(capsys.readouterr().out)["result"] == "ready"

    main(["deploy", "plan", str(service), "--deployment-path",
          "/srv/services/sherpa", "--json"])
    _, _, body, _ = _Handler.received[-1]
    assert body["deployment_path"] == "/srv/services/sherpa"


def test_logout_removes_session(server, monkeypatch):
    _, session_file = server
    _Handler.routes = {
        ("POST", "/api/v1/auth/login"): (200, {
            "ok": True, "username": "admin", "csrf_token": "csrf-123"}),
        ("POST", "/api/v1/auth/logout"): (200, {"ok": True}),
    }
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret-pass")
    main(["auth", "login", "--username", "admin", "--json"])
    assert session_file.exists()

    main(["auth", "logout", "--json"])
    assert not session_file.exists()

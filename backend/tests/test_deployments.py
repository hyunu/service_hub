"""Phase 3 배포 계획/실행 테스트 (REQUIREMENTS §13, §19.4)."""
from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

from app.db import get_session_factory
from app.dependencies import set_compose_runner
from app.docker_client import ComposeResult
from app.models import Container, Deployment, PortReservation, Service
from conftest import make_fake_container, mutate


def test_packaged_schema_matches_repo_schema():
    repo = Path(__file__).resolve().parents[2]
    packaged = repo / "backend" / "app" / "schemas" / "service.schema.v1.json"
    canonical = repo / "schemas" / "service.schema.v1.json"
    assert json.loads(packaged.read_text(encoding="utf-8")) == \
        json.loads(canonical.read_text(encoding="utf-8")), \
        "backend/app/schemas 복사본이 저장소 루트 schemas/와 다릅니다. 동기화하세요."


def _free_port() -> int:
    for port in range(50000, 50100):
        sock = socket.socket()
        try:
            sock.bind(("0.0.0.0", port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError("테스트용 5만번대 빈 포트를 찾지 못했습니다")


def _service_text(port: int, *, host_port: int | None = None, privileged: bool = False) -> str:
    hp = host_port or port
    return f"""schema_version: 1
service:
  id: sherpa
  name: Sherpa
  description: 테스트 서비스
  category: web
deployment:
  type: docker-compose
  compose_file: compose.yaml
endpoints:
  - name: web
    type: http
    exposure: host
    host_port: {hp}
    container: web
    container_port: 80
containers:
  - name: web
    role: frontend
    required: true
volumes:
  - name: sherpa-data
    purpose: 애플리케이션 데이터
    backup_required: false
operations:
  healthcheck_required: true
  backup_required: false
  restart_policy: unless-stopped
security:
  expose_database: false
  required_env: [SHERPA_AUTH_PASSWORD]
"""


def _compose_text(port: int, *, host_port: int | None = None, privileged: bool = False,
                  docker_socket: bool = False) -> str:
    hp = host_port or port
    extra = "    privileged: true\n" if privileged else ""
    mounts = "      - sherpa-data:/app/data\n"
    if docker_socket:
        mounts += "      - /var/run/docker.sock:/var/run/docker.sock\n"
    return f"""name: sherpa
services:
  web:
    image: nginx:alpine
    container_name: sherpa-web
    restart: unless-stopped
{extra}    ports:
      - "{hp}:80"
    volumes:
{mounts}volumes:
  sherpa-data:
"""


def _write_service(tmp_path, settings, *, host_port: int | None = None,
                   privileged: bool = False, docker_socket: bool = False):
    port = _free_port()
    services = tmp_path / "services"
    service_dir = services / "sherpa"
    service_dir.mkdir(parents=True)
    (service_dir / "service.yaml").write_text(_service_text(port, host_port=host_port,
                                                             privileged=privileged),
                                              encoding="utf-8")
    (service_dir / "compose.yaml").write_text(_compose_text(port, host_port=host_port,
                                                            privileged=privileged,
                                                            docker_socket=docker_socket),
                                             encoding="utf-8")
    (service_dir / ".env.example").write_text("SHERPA_AUTH_PASSWORD=\n", encoding="utf-8")
    settings.services_dir = str(services)
    settings.healthcheck_timeout = 0
    settings.healthcheck_interval = 0.01
    settings.healthcheck_ports = False
    definition = yaml.safe_load((service_dir / "service.yaml").read_text(encoding="utf-8"))
    return service_dir, definition, port


class FakeComposeRunner:
    def __init__(self, gateway=None, *, validate_ok: bool = True,
                 up_ok: bool = True, on_up=None) -> None:
        self.gateway = gateway
        self.validate_ok = validate_ok
        self.up_ok = up_ok
        self.on_up = on_up
        self.calls: list[tuple] = []

    def validate(self, project_dir: str, compose_file: str, project_name: str) -> ComposeResult:
        self.calls.append(("validate", project_dir, compose_file, project_name))
        return ComposeResult(self.validate_ok, 0 if self.validate_ok else 1, "",
                             "" if self.validate_ok else "compose syntax error")

    def up(self, project_dir: str, compose_file: str, project_name: str) -> ComposeResult:
        self.calls.append(("up", project_dir, compose_file, project_name))
        if self.up_ok and self.on_up is not None:
            self.on_up()
        return ComposeResult(self.up_ok, 0 if self.up_ok else 1,
                             "up ok" if self.up_ok else "",
                             "" if self.up_ok else "up failed")


@pytest.fixture(autouse=True)
def _reset_runner():
    yield
    set_compose_runner(None)


def _plan(client, service_dir, definition, *, csrf: bool = True):
    body = {"service_definition": definition, "deployment_path": str(service_dir)}
    if csrf:
        return mutate(client, "POST", "/api/v1/deployments/plan", json=body)
    return client.post("/api/v1/deployments/plan", json=body)


def test_plan_ready_and_reports_ports(client, settings, tmp_path, gateway):
    service_dir, definition, port = _write_service(tmp_path, settings)
    set_compose_runner(FakeComposeRunner(gateway))

    r = _plan(client, service_dir, definition)
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["result"] == "ready", plan
    assert plan["project_name"] == "sherpa"
    assert plan["validation"]["schema"]["status"] == "pass"
    assert any(p["host_port"] == port for p in plan["ports"])
    assert plan["requires_confirmation"] is True


def test_plan_blocks_port_outside_50000_policy(client, settings, tmp_path, gateway):
    service_dir, definition, port = _write_service(tmp_path, settings, host_port=8080)
    set_compose_runner(FakeComposeRunner(gateway))

    plan = _plan(client, service_dir, definition).json()
    assert plan["result"] == "blocked"
    codes = {b["code"] for b in plan["blocked_reasons"]}
    assert "port_policy" in codes


def test_plan_blocks_privileged_and_docker_socket(client, settings, tmp_path, gateway):
    service_dir, definition, _ = _write_service(tmp_path, settings, privileged=True,
                                                docker_socket=True)
    set_compose_runner(FakeComposeRunner(gateway))

    plan = _plan(client, service_dir, definition).json()
    assert plan["result"] == "blocked"
    codes = {b["code"] for b in plan["blocked_reasons"]}
    assert "privileged_container" in codes
    assert "docker_socket_mount" in codes


def test_plan_blocks_path_traversal(client, settings, tmp_path, gateway):
    service_dir, definition, _ = _write_service(tmp_path, settings)
    set_compose_runner(FakeComposeRunner(gateway))

    r = mutate(client, "POST", "/api/v1/deployments/plan", json={
        "service_definition": definition,
        "deployment_path": str(tmp_path / "somewhere-else"),
    })
    plan = r.json()
    assert plan["result"] == "blocked"
    assert any(b["code"] == "invalid_deployment_path" for b in plan["blocked_reasons"])


def test_malformed_definition_is_blocked_not_500(client):
    r = client.post("/api/v1/deployments/plan", json={
        "service_definition": {"service": "bad", "deployment": [], "endpoints": "no"}})
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "blocked"


def test_invalid_service_id_cannot_escape_services_root(client, settings, gateway):
    definition = yaml.safe_load(_service_text(50080))
    definition["service"]["id"] = "../etc"
    set_compose_runner(FakeComposeRunner(gateway))

    r = client.post("/api/v1/deployments/plan", json={"service_definition": definition})
    plan = r.json()
    assert plan["result"] == "blocked"
    assert any(b["code"] == "invalid_service_id" for b in plan["blocked_reasons"])

    applied = mutate(client, "POST", "/api/v1/deployments",
                     json={"service_id": "../etc", "confirmed": True})
    assert applied.status_code == 422
    assert applied.json()["code"] == "invalid_service_id"


def test_plan_is_allowed_on_loopback_without_login(anon_client, settings, tmp_path, gateway):
    service_dir, definition, _ = _write_service(tmp_path, settings)
    set_compose_runner(FakeComposeRunner(gateway))

    r = _plan(anon_client, service_dir, definition, csrf=False)
    assert r.status_code == 200, r.text
    assert "result" in r.json()


def test_apply_is_disabled_by_default(client, settings, tmp_path):
    service_dir, definition, _ = _write_service(tmp_path, settings)
    r = mutate(client, "POST", "/api/v1/deployments",
               json={"service_id": "sherpa", "confirmed": True})
    assert r.status_code == 503
    assert r.json()["code"] == "deploy_disabled"


def test_apply_requires_confirmation(client, settings, tmp_path, gateway):
    _write_service(tmp_path, settings)
    settings.enable_deploy = True
    set_compose_runner(FakeComposeRunner(gateway))

    r = mutate(client, "POST", "/api/v1/deployments",
               json={"service_id": "sherpa", "confirmed": False})
    assert r.status_code == 422
    assert r.json()["code"] == "confirmation_required"


def test_apply_requires_authentication(anon_client, settings, tmp_path, gateway):
    _write_service(tmp_path, settings)
    settings.enable_deploy = True
    r = anon_client.post("/api/v1/deployments",
                         json={"service_id": "sherpa", "confirmed": True})
    assert r.status_code == 401


def test_apply_blocked_plan_does_not_run_compose(client, settings, tmp_path, gateway):
    _write_service(tmp_path, settings, privileged=True)
    settings.enable_deploy = True
    runner = FakeComposeRunner(gateway)
    set_compose_runner(runner)

    r = mutate(client, "POST", "/api/v1/deployments",
               json={"service_id": "sherpa", "confirmed": True})
    assert r.status_code == 422
    assert r.json()["code"] == "plan_blocked"
    assert not any(call[0] == "up" for call in runner.calls)


def test_apply_success_reserves_port_and_records_history(client, settings, tmp_path, gateway):
    service_dir, definition, port = _write_service(tmp_path, settings)
    settings.enable_deploy = True
    container = make_fake_container("sherpa-web-1", "sherpa-web", project="sherpa",
                                    service="web", running=True, host_port=port,
                                    container_port=80)
    runner = FakeComposeRunner(gateway, on_up=lambda: gateway.containers.append(container))
    set_compose_runner(runner)

    r = mutate(client, "POST", "/api/v1/deployments",
               json={"service_id": "sherpa", "confirmed": True})
    assert r.status_code == 202, r.text
    dep_id = r.json()["deployment_id"]

    detail = client.get(f"/api/v1/deployments/{dep_id}").json()
    assert detail["status"] == "succeeded", detail
    assert [s["status"] for s in detail["steps"]] == [
        "succeeded", "succeeded", "succeeded", "succeeded"]
    assert detail["plan"]["result"] == "ready"

    svc = client.get("/api/v1/services/sherpa").json()
    assert svc["status"] == "running"
    assert svc["last_deployed_at"] is not None

    db = get_session_factory()()
    try:
        res = db.execute(select(PortReservation).where(
            PortReservation.service_id == "sherpa",
            PortReservation.host_port == port)).scalar_one()
        assert res.state == "reserved"
    finally:
        db.close()

    logs = client.get(f"/api/v1/deployments/{dep_id}/logs").json()
    assert any("succeeded" in line["message"] for line in logs["lines"])
    assert any(call[0] == "up" for call in runner.calls)
    # 기존 무관 컨테이너를 삭제/재생성하는 경로가 없다
    assert all(call[0] in ("validate", "up") for call in runner.calls)


def test_apply_healthcheck_failure_marks_failed(client, settings, tmp_path, gateway):
    _write_service(tmp_path, settings)
    settings.enable_deploy = True
    # up은 성공하지만 컨테이너가 나타나지 않아 헬스체크 실패
    set_compose_runner(FakeComposeRunner(gateway))

    r = mutate(client, "POST", "/api/v1/deployments",
               json={"service_id": "sherpa", "confirmed": True})
    assert r.status_code == 202, r.text
    detail = client.get(f"/api/v1/deployments/{r.json()['deployment_id']}").json()
    assert detail["status"] == "failed"
    assert "헬스체크" in (detail["error"] or "")
    svc = client.get("/api/v1/services/sherpa").json()
    assert svc["status"] == "error"


def test_interrupted_deployment_is_marked_failed_on_recovery(client, settings):
    from app.services.deployments import recover_interrupted_deployments

    db = get_session_factory()()
    try:
        db.add(Service(id="sherpa", name="Sherpa"))
        db.flush()
        db.add(Deployment(id="dep-stale-1", service_id="sherpa", status="running",
                          requested_by="tester", plan={}))
        db.commit()
    finally:
        db.close()

    assert recover_interrupted_deployments() == 1
    detail = client.get("/api/v1/deployments/dep-stale-1").json()
    assert detail["status"] == "failed"
    assert "재시작" in (detail["error"] or "")


def test_delete_service_blocked_while_deployment_active(client, settings, tmp_path):
    db = get_session_factory()()
    try:
        db.add(Service(id="sherpa", name="Sherpa"))
        db.flush()
        db.add(Deployment(id="dep-active-delete", service_id="sherpa", status="running",
                          requested_by="tester", plan={}))
        db.commit()
    finally:
        db.close()

    r = mutate(client, "DELETE", "/api/v1/services/sherpa?confirm=sherpa")
    assert r.status_code == 409
    assert r.json()["code"] == "deployment_in_progress"


def test_duplicate_active_deployment_rejected(client, settings, tmp_path, gateway):
    _write_service(tmp_path, settings)
    settings.enable_deploy = True
    set_compose_runner(FakeComposeRunner(gateway))
    db = get_session_factory()()
    try:
        db.add(Deployment(id="dep-active-1", service_id="sherpa", status="running",
                          requested_by="tester", plan={}))
        db.commit()
    finally:
        db.close()

    r = mutate(client, "POST", "/api/v1/deployments",
               json={"service_id": "sherpa", "confirmed": True})
    assert r.status_code == 409
    assert r.json()["code"] == "deployment_in_progress"


def test_plan_blocks_compose_project_used_by_another_service(client, settings, tmp_path, gateway):
    service_dir, definition, _ = _write_service(tmp_path, settings)
    db = get_session_factory()()
    try:
        db.add(Service(id="other-app", name="Other App"))
        db.flush()
        db.add(Container(container_id="other-1", name="other-web",
                         compose_project="sherpa", service_id="other-app",
                         labels={}))
        db.commit()
    finally:
        db.close()
    set_compose_runner(FakeComposeRunner(gateway))

    plan = _plan(client, service_dir, definition).json()
    assert plan["result"] == "blocked"
    assert any(b["code"] in ("project_in_use", "project_unmanaged")
               for b in plan["blocked_reasons"])

"""Phase 3 — 표준 배포 계획/실행기 (REQUIREMENTS §13).

안전 원칙:
  * 계획(POST /deployments/plan)은 상태를 바꾸지 않는다.
  * 실행(POST /deployments)은 ``HUB_ENABLE_DEPLOY=true`` + ``confirmed=true``가
    모두 있어야 하며, 등록된 서비스 디렉터리 안의 Compose 파일만 다룬다.
  * Docker 변경은 ``docker_client.ComposeRunner``의 고정된 두 동작
    (config 검증, up -d --remove-orphans)만 사용한다. 임의 셸/다운/prune 없음.
  * 기존 서비스와 같은 Compose 프로젝트를 재사용하지 않으면 배포를 차단한다.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import jsonschema
import psutil
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..docker_client import (
    HUB_SELF_PROJECT, ComposeResult, ComposeRunner, DockerGateway,
)
from ..models import (
    Container, Deployment, DeploymentStep, Endpoint, PortReservation, Service,
    ServiceComponent, utcnow,
)
from ..security import HubError
from . import ports as portsvc
from .events import record_audit, record_event

SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
ACTIVE_STATUSES = ("queued", "validating", "running", "verifying")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
PORT_MIN, PORT_MAX = 50000, 59999
DATABASE_ROLES = {"database", "cache"}
SENSITIVE_MOUNT_PREFIXES = (
    "/", "/etc", "/boot", "/dev", "/proc", "/sys", "/root", "/home",
    "/var/run", "/var/lib/docker", "/run",
)
SENSITIVE_MOUNT_EXACT = {"/", "/etc", "/boot", "/dev", "/proc", "/sys", "/root",
                         "/var/run", "/var/lib/docker", "/run"}
_HUB_SELF_NAMES = {"hub-backend", "hub-frontend", "service-hub"}
_SCHEMA: dict | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _schema_path() -> Path | None:
    """패키지 내부 스키마를 우선하고, 소스 체크아웃에서는 저장소 루트도 탐색한다."""
    packaged = Path(__file__).resolve().parent.parent / "schemas" / "service.schema.v1.json"
    if packaged.is_file():
        return packaged
    repo = Path(__file__).resolve().parents[3] / "schemas" / "service.schema.v1.json"
    return repo if repo.is_file() else None


def _schema() -> dict:
    global _SCHEMA
    if _SCHEMA is None:
        path = _schema_path()
        if path is None:
            raise HubError(status_code=500,
                           detail="service.schema.v1.json 스키마 파일을 찾을 수 없습니다",
                           code="schema_missing")
        _SCHEMA = json.loads(path.read_text(encoding="utf-8"))
    return _SCHEMA


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _block(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _warn(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _tail(text: str | None, limit: int = 2000) -> str:
    if not text:
        return ""
    return text[-limit:]


_SECRET_RE = re.compile(r"(?i)(password|passwd|token|secret|key)\s*([:=])\s*\S+")


def _redact(text: str | None, limit: int = 2000) -> str:
    if not text:
        return ""
    return _SECRET_RE.sub(r"\1\2***", _tail(text, limit))


# ------------------------------------------------------------------ inputs

def load_definition(path: Path) -> dict:
    if not path.is_file():
        raise HubError(status_code=404, detail=f"service.yaml을 찾을 수 없습니다: {path.name}",
                       code="service_definition_not_found")
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise HubError(status_code=422, detail=f"service.yaml 파싱 실패: {exc}",
                       code="invalid_service_yaml") from exc
    if not isinstance(doc, dict):
        raise HubError(status_code=422, detail="service.yaml 최상위는 객체여야 합니다",
                       code="invalid_service_yaml")
    return doc


def validate_schema(definition: dict) -> list[str]:
    validator = jsonschema.Draft7Validator(_schema())
    errors = sorted(validator.iter_errors(definition), key=lambda e: list(e.absolute_path))
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}"
        for e in errors
    ]


def resolve_service_dir(settings: Settings, service_id: str,
                        deployment_path: str | None = None) -> Path:
    if not SERVICE_ID_RE.match(service_id):
        raise HubError(status_code=422,
                       detail="서비스 ID는 영문 소문자/숫자/하이픈이어야 합니다",
                       code="invalid_service_id")
    root = Path(settings.services_dir).expanduser().resolve()
    expected = (root / service_id).resolve()
    try:
        if not expected.is_relative_to(root):
            raise ValueError
    except ValueError as exc:
        raise HubError(status_code=422,
                       detail="서비스 경로가 허용 루트를 벗어났습니다",
                       code="invalid_deployment_path") from exc
    if deployment_path:
        actual = Path(deployment_path).expanduser().resolve()
        if actual != expected:
            raise HubError(
                status_code=422,
                detail=f"deployment_path는 서비스 ID 기준 경로여야 합니다: {expected}",
                code="invalid_deployment_path",
            )
    return expected


def _resolve_compose(service_dir: Path, compose_file: str) -> Path:
    if not compose_file or Path(compose_file).is_absolute() \
            or ".." in Path(compose_file).parts:
        raise HubError(status_code=422, detail="compose_file은 서비스 디렉터리 내 상대 파일명이어야 합니다",
                       code="invalid_compose_file")
    path = (service_dir / compose_file).resolve()
    try:
        if not path.is_relative_to(service_dir):
            raise ValueError
    except ValueError as exc:
        raise HubError(status_code=422, detail="Compose 파일이 서비스 디렉터리를 벗어났습니다",
                       code="invalid_compose_file") from exc
    if not path.is_file():
        raise HubError(status_code=422, detail=f"Compose 파일이 없습니다: {compose_file}",
                       code="compose_not_found")
    return path


def _load_compose(path: Path) -> dict:
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise HubError(status_code=422, detail=f"Compose 파싱 실패: {exc}",
                       code="invalid_compose") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) \
            or not doc["services"]:
        raise HubError(status_code=422, detail="Compose에는 하나 이상의 services가 필요합니다",
                       code="invalid_compose")
    return doc


# ------------------------------------------------------------- validation

def _env_keys(path: Path) -> set[str]:
    keys: set[str] = set()
    if not path.is_file():
        return keys
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            keys.add(key)
    return keys


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _compose_env_files(compose: dict) -> list[str]:
    out: list[str] = []
    for svc in (compose.get("services") or {}).values():
        if not isinstance(svc, dict):
            continue
        for entry in _as_list(svc.get("env_file")):
            if isinstance(entry, str):
                out.append(entry)
            elif isinstance(entry, dict) and entry.get("path"):
                out.append(str(entry["path"]))
    return out


def _published_ports(compose: dict) -> list[dict]:
    """Compose ``ports``에서 호스트에 publish되는 포트만 뽑는다."""
    out: list[dict] = []
    for svc_name, svc in (compose.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        for entry in _as_list(svc.get("ports")):
            host_port: int | None = None
            container_port: int | None = None
            protocol = "tcp"
            if isinstance(entry, dict):
                published = entry.get("published")
                if published not in (None, ""):
                    try:
                        host_port = int(published)
                    except (TypeError, ValueError):
                        continue
                target = entry.get("target")
                if target not in (None, ""):
                    try:
                        container_port = int(target)
                    except (TypeError, ValueError):
                        container_port = None
                protocol = str(entry.get("protocol") or "tcp")
            else:
                spec = str(entry)
                if "/" in spec:
                    spec, protocol = spec.rsplit("/", 1)
                parts = spec.split(":")
                if len(parts) < 2:
                    continue
                try:
                    host_port = int(parts[-2])
                    container_port = int(parts[-1])
                except (TypeError, ValueError):
                    continue
            if host_port is not None:
                out.append({"service": svc_name, "host_port": host_port,
                            "container_port": container_port,
                            "protocol": protocol if protocol in ("tcp", "udp") else "tcp"})
    return out


def _definition_ports(definition: dict) -> list[dict]:
    out: list[dict] = []
    for ep in _list(definition.get("endpoints")):
        if not isinstance(ep, dict) or ep.get("exposure") != "host":
            continue
        try:
            host_port = int(ep.get("host_port"))
        except (TypeError, ValueError):
            continue
        try:
            container_port = int(ep.get("container_port"))
        except (TypeError, ValueError):
            container_port = None
        protocol = "udp" if ep.get("type") == "udp" else "tcp"
        out.append({"service": ep.get("container") or ep.get("name"),
                    "name": ep.get("name"), "host_port": host_port,
                    "container_port": container_port,
                    "protocol": protocol})
    return out


def _gateway_bindings(gateway: DockerGateway | None) -> dict[tuple[str, int], Any]:
    if gateway is None:
        return {}
    snaps = gateway.list_containers()
    if snaps is None:
        return {}
    out: dict[tuple[str, int], Any] = {}
    for snap in snaps:
        for p in snap.ports:
            if p.get("host_port"):
                out[(p.get("proto") or "tcp", int(p["host_port"]))] = snap
    return out


def _check_ports(db: Session, settings: Settings, service_id: str,
                 definition: dict, compose: dict,
                 gateway: DockerGateway | None = None,
                 project_name: str = "") -> tuple[dict, list[dict], list[dict]]:
    declared = _definition_ports(definition)
    published = _published_ports(compose)
    merged: dict[tuple[str, int], dict] = {}
    for item in declared + published:
        key = (item["protocol"], int(item["host_port"]))
        entry = merged.setdefault(key, {
            "host_port": key[1], "protocol": key[0],
            "sources": [], "container_port": item.get("container_port"),
        })
        source = {"kind": "endpoint" if item in declared else "compose",
                  "service": item.get("service"), "name": item.get("name")}
        if source not in entry["sources"]:
            entry["sources"].append(source)

    registry = portsvc.build_registry(db)
    by_key = {(i["protocol"], i["host_port"]): i for i in registry}
    reservations = {
        (r.protocol, r.host_port): r
        for r in db.execute(select(PortReservation)).scalars()
    }
    protected = set(settings.protected_ports) | {settings.port}
    gateway_bindings = _gateway_bindings(gateway)
    blocks: list[dict] = []
    warnings: list[dict] = []
    items: list[dict] = []

    for key, entry in sorted(merged.items(), key=lambda kv: kv[0][1]):
        protocol, host_port = key
        if not (PORT_MIN <= host_port <= PORT_MAX):
            blocks.append(_block(
                "port_policy",
                f"호스트 포트 {host_port}/{protocol}는 정책 범위({PORT_MIN}-{PORT_MAX}) 밖입니다",
            ))
        if host_port in protected:
            blocks.append(_block("protected_port",
                                 f"포트 {host_port}/{protocol}는 보호 포트입니다"))
        res = reservations.get(key)
        if res is not None and res.service_id != service_id:
            blocks.append(_block(
                "port_reserved_other",
                f"포트 {host_port}/{protocol}은 {res.service_id}가 예약했습니다",
            ))
        reg = by_key.get(key)
        if reg is not None and reg.get("in_use"):
            if reg.get("service_id") == service_id:
                entry["state"] = "in_use_by_service"
            else:
                blocks.append(_block(
                    "port_in_use",
                    f"포트 {host_port}/{protocol}은 "
                    f"{reg.get('container_name') or reg.get('service_id') or '다른 컨테이너'}가 점유 중입니다",
                ))
        elif key in gateway_bindings:
            snap = gateway_bindings[key]
            if project_name and snap.compose_project == project_name:
                entry["state"] = "in_use_by_service"
            else:
                blocks.append(_block(
                    "port_in_use",
                    f"포트 {host_port}/{protocol}은 {snap.name} 컨테이너가 점유 중입니다",
                ))
        elif res is None:
            entry["state"] = "available"
            warnings.append(_warn(
                "port_not_reserved",
                f"포트 {host_port}/{protocol} 예약이 없습니다. 배포 시 자동 예약을 시도합니다",
            ))
        else:
            entry["state"] = "reserved"
        if entry.get("state") != "in_use_by_service" \
                and not portsvc.is_port_free_on_host(host_port, "0.0.0.0", protocol):
            blocks.append(_block(
                "port_bind_failed",
                f"호스트에서 포트 {host_port}/{protocol} 바인딩이 불가능합니다",
            ))
        items.append(entry)

    # service.yaml과 Compose publish 포트의 불일치 경고
    declared_keys = {(p["protocol"], int(p["host_port"])) for p in declared}
    published_keys = {(p["protocol"], int(p["host_port"])) for p in published}
    for item in published:
        key = (item["protocol"], int(item["host_port"]))
        if key not in declared_keys:
            warnings.append(_warn(
                "undeclared_published_port",
                f"Compose의 {item['service']} 포트 {item['host_port']}/{item['protocol']}가 "
                "service.yaml endpoints에 없습니다",
            ))
    for item in declared:
        key = (item["protocol"], int(item["host_port"]))
        if key not in published_keys:
            warnings.append(_warn(
                "host_port_not_published",
                f"service.yaml의 {item.get('name') or item.get('service')} 호스트 포트 "
                f"{item['host_port']}/{item['protocol']}가 Compose ports에 없습니다",
            ))

    status = "fail" if blocks else ("warn" if warnings else "pass")
    return {"status": status, "items": items}, blocks, warnings


def _check_env(definition: dict, service_dir: Path, compose: dict) -> tuple[dict, list[dict], list[dict]]:
    blocks: list[dict] = []
    warnings: list[dict] = []
    required = [str(x) for x in _list(_dict(definition.get("security")).get("required_env"))]
    example = service_dir / ".env.example"
    missing: list[str] = []
    if required:
        keys = _env_keys(example)
        missing = [name for name in required if name not in keys]
        if not example.is_file():
            blocks.append(_block(
                "missing_env_example",
                ".env.example이 없어 필수 환경 변수 이름을 확인할 수 없습니다",
            ))
        elif missing:
            blocks.append(_block(
                "missing_required_env",
                f".env.example에 없는 필수 환경 변수: {', '.join(missing)}",
            ))

    files = _compose_env_files(compose)
    missing_files: list[str] = []
    for rel in files:
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            blocks.append(_block("invalid_env_file", f"env_file 경로가 허용되지 않습니다: {rel}"))
            continue
        if not (service_dir / rel).is_file():
            missing_files.append(rel)
            blocks.append(_block("missing_env_file", f"env_file이 없습니다: {rel}"))

    return {
        "status": "fail" if blocks else ("warn" if warnings else "pass"),
        "required": required, "missing": missing,
        "env_files": files, "missing_files": missing_files,
        "note": ".env 값은 읽지 않습니다. 존재 여부와 이름만 확인합니다.",
    }, blocks, warnings


def _is_sensitive_mount(source: str) -> bool:
    if source == "~" or source.startswith("~/"):
        return True
    if not source.startswith("/"):
        return False
    normalized = "/" + source.strip("/")
    if normalized in SENSITIVE_MOUNT_EXACT:
        return True
    return any(normalized == p or normalized.startswith(p.rstrip("/") + "/")
               for p in SENSITIVE_MOUNT_PREFIXES if p != "/")


def _check_compose_security(definition: dict, compose: dict,
                            service_dir: Path) -> tuple[dict, list[dict], list[dict]]:
    blocks: list[dict] = []
    warnings: list[dict] = []
    roles = {c.get("name"): c.get("role")
             for c in _list(definition.get("containers")) if isinstance(c, dict)}
    db_components = {name for name, role in roles.items() if role in DATABASE_ROLES}
    if _dict(definition.get("security")).get("expose_database"):
        blocks.append(_block("database_exposure_not_allowed",
                             "security.expose_database=true는 허용되지 않습니다"))

    for section in ("secrets", "configs"):
        for key, value in (compose.get(section) or {}).items():
            if not isinstance(value, dict) or not value.get("file"):
                continue
            file_path = str(value["file"])
            rel = Path(file_path)
            if rel.is_absolute() or ".." in rel.parts:
                blocks.append(_block("compose_file_reference_escape",
                                     f"{section}.{key}: 서비스 디렉터리 밖 파일 참조({file_path})는 금지됩니다"))

    for name, svc in (compose.get("services") or {}).items():
        if not isinstance(svc, dict):
            blocks.append(_block("invalid_compose_service", f"{name}: 서비스 정의가 객체가 아닙니다"))
            continue
        if svc.get("privileged") is True:
            blocks.append(_block("privileged_container", f"{name}: privileged: true는 금지됩니다"))
        if str(svc.get("network_mode") or "").lower() == "host":
            blocks.append(_block("host_network", f"{name}: network_mode: host는 금지됩니다"))
        if str(svc.get("pid") or "").lower() == "host":
            blocks.append(_block("host_pid", f"{name}: pid: host는 금지됩니다"))
        if str(svc.get("ipc") or "").lower() == "host":
            blocks.append(_block("host_ipc", f"{name}: ipc: host는 금지됩니다"))
        for cap in _as_list(svc.get("cap_add")):
            if str(cap).upper() in ("SYS_ADMIN", "ALL"):
                blocks.append(_block("dangerous_capability",
                                     f"{name}: cap_add {cap}는 금지됩니다"))
        if svc.get("include") or svc.get("extends"):
            blocks.append(_block("compose_include",
                                 f"{name}: include/extends는 허용되지 않습니다"))
        cname = svc.get("container_name")
        if cname and (str(cname) in _HUB_SELF_NAMES or str(cname).startswith("hub-")):
            blocks.append(_block("hub_self_collision",
                                 f"{name}: Hub 자기 컨테이너 이름({cname})과 충돌합니다"))

        image = str(svc.get("image") or "").lower()
        db_image = any(token in image for token in (
            "postgres", "mysql", "mariadb", "mongo", "redis", "valkey"))
        if (name in db_components or db_image) \
                and _published_ports({"services": {name: svc}}):
            blocks.append(_block("database_port_exposed",
                                 f"{name}: database/cache 구성요소에 호스트 포트가 노출되었습니다"))

        build = svc.get("build")
        if build:
            context = build.get("context") if isinstance(build, dict) else build
            if context:
                ctx = Path(str(context))
                if ctx.is_absolute() or ".." in ctx.parts:
                    blocks.append(_block("build_context_escape",
                                         f"{name}: build context가 서비스 디렉터리를 벗어납니다"))

        for vol in _as_list(svc.get("volumes")):
            if isinstance(vol, dict):
                source = str(vol.get("source") or vol.get("src") or "")
            else:
                parts = str(vol).split(":")
                source = parts[0] if len(parts) >= 2 else ""
            if not source:
                continue
            if ".." in Path(source).parts:
                blocks.append(_block("volume_escape",
                                     f"{name}: 상대 경로 마운트({source})가 서비스 디렉터리를 벗어납니다"))
            elif "docker.sock" in source:
                blocks.append(_block("docker_socket_mount",
                                     f"{name}: Docker 소켓 마운트는 금지됩니다"))
            elif _is_sensitive_mount(source):
                blocks.append(_block("sensitive_mount",
                                     f"{name}: 민감한 호스트 경로 마운트({source})는 금지됩니다"))
            elif source.startswith("/"):
                warnings.append(_warn("host_bind_mount",
                                      f"{name}: 호스트 경로 마운트({source}) — 데이터 보호를 확인하세요"))

    status = "fail" if blocks else ("warn" if warnings else "pass")
    return {"status": status}, blocks, warnings


def _check_resources(definition: dict) -> dict:
    mem = psutil.virtual_memory()
    cpu_count = psutil.cpu_count(logical=True) or 1
    resources = _dict(definition.get("resources"))
    limit = resources.get("memory_limit_mb")
    cpu_limit = resources.get("cpu_limit")
    warnings: list[dict] = []
    if isinstance(limit, (int, float)) and limit > 0:
        available_mb = mem.available / 1048576
        if limit > available_mb * 0.9:
            warnings.append(_warn(
                "memory_limit_high",
                f"메모리 제한 {limit}MB가 현재 가용 메모리 {available_mb:.0f}MB의 90%를 넘습니다",
            ))
    if isinstance(cpu_limit, (int, float)) and cpu_limit > cpu_count:
        warnings.append(_warn(
            "cpu_limit_high",
            f"CPU 제한 {cpu_limit}이 논리 코어 {cpu_count}개를 넘습니다",
        ))
    return {
        "status": "warn" if warnings else "pass",
        "available_memory_mb": round(mem.available / 1048576, 1),
        "logical_cpus": cpu_count,
        "warnings": warnings,
    }


def _existing_containers(db: Session, service_id: str) -> list[Container]:
    return list(db.execute(select(Container).where(Container.service_id == service_id)).scalars())


def _resolve_project_name(db: Session, service_id: str, definition: dict,
                          compose: dict) -> tuple[str, list[dict], list[dict]]:
    blocks: list[dict] = []
    warnings: list[dict] = []
    rows = _existing_containers(db, service_id)
    projects = {r.compose_project for r in rows if r.compose_project}
    if len(projects) > 1:
        blocks.append(_block(
            "multiple_compose_projects",
            f"서비스 {service_id}의 컨테이너가 여러 Compose 프로젝트에 속해 있습니다: "
            f"{', '.join(sorted(projects))}",
        ))
    if projects:
        name = sorted(projects)[0]
    else:
        name = (compose.get("name")
                or _dict(definition.get("deployment")).get("project_name")
                or service_id)
        name = str(name)
    if not PROJECT_RE.match(name) or name in _HUB_SELF_NAMES:
        blocks.append(_block("invalid_project_name",
                             f"Compose 프로젝트 이름이 허용되지 않습니다: {name}"))
        name = service_id

    # 같은 프로젝트를 다른 서비스/미관리 컨테이너가 쓰고 있으면 차단
    for row in db.execute(select(Container).where(
            Container.compose_project == name)).scalars():
        if row.service_id not in (None, service_id):
            blocks.append(_block(
                "project_in_use",
                f"Compose 프로젝트 {name}은 서비스 {row.service_id}가 사용 중입니다",
            ))
            break
        if row.service_id is None:
            blocks.append(_block(
                "project_unmanaged",
                f"Compose 프로젝트 {name}에 미관리 컨테이너가 있습니다. 먼저 연결하세요",
            ))
            break
        if (row.labels or {}).get("com.hub.managed"):
            blocks.append(_block("hub_self_project",
                                 f"Compose 프로젝트 {name}은 Hub 자기 컨테이너입니다"))
            break

    existing_project = next(iter(projects), None)
    requested = (compose.get("name")
                 or _dict(definition.get("deployment")).get("project_name"))
    if existing_project and requested and str(requested) != existing_project:
        warnings.append(_warn(
            "project_name_ignored",
            f"기존 컨테이너 프로젝트({existing_project})를 유지합니다 (정의: {requested})",
        ))
    if name == HUB_SELF_PROJECT:
        blocks.append(_block("hub_self_project", "Hub 자기 프로젝트에는 배포할 수 없습니다"))
    return name, blocks, warnings


def _changes(db: Session, service_id: str, compose: dict) -> tuple[list[dict], dict]:
    rows = _existing_containers(db, service_id)
    by_compose = {r.compose_service: r for r in rows if r.compose_service}
    changes: list[dict] = []
    restarts: list[str] = []
    for name, svc in (compose.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        image = svc.get("image")
        row = by_compose.get(name)
        if row is None:
            changes.append({"component": name, "action": "create",
                            "reason": "컨테이너가 없습니다"})
            continue
        if image and row.image and image != row.image:
            changes.append({"component": name, "action": "recreate",
                            "reason": f"이미지 변경 {row.image} → {image}"})
            restarts.append(name)
        elif row.state != "running":
            changes.append({"component": name, "action": "start",
                            "reason": f"현재 상태 {row.state}"})
            restarts.append(name)
        else:
            changes.append({"component": name, "action": "recreate",
                            "reason": "Compose 적용 시 구성이 변경되면 재생성됩니다"})
            restarts.append(name)
    return changes, {"restarts": restarts, "affects_existing": bool(rows)}


def _data(definition: dict, compose: dict) -> tuple[list[dict], list[dict]]:
    warnings: list[dict] = []
    items: list[dict] = []
    for vol in _list(definition.get("volumes")):
        if not isinstance(vol, dict):
            continue
        items.append({"name": vol.get("name"), "action": "keep_or_create",
                      "backup_required": bool(vol.get("backup_required"))})
        if vol.get("backup_required"):
            warnings.append(_warn("backup_required",
                                  f"배포 전 볼륨 {vol.get('name')} 백업이 필요합니다"))
    for name in _dict(compose.get("volumes")):
        if not any(i["name"] == name for i in items):
            items.append({"name": name, "action": "keep_or_create",
                          "backup_required": False})
    return items, warnings


def _compose_validation(runner: ComposeRunner, service_dir: Path,
                        compose_file: str, project_name: str) -> tuple[dict, list[dict]]:
    result: ComposeResult = runner.validate(str(service_dir), compose_file, project_name)
    if result.ok:
        return {"status": "pass", "detail": "docker compose config 통과"}, []
    detail = _redact(result.stderr or result.stdout, 1200)
    return ({"status": "fail", "detail": detail or "docker compose config 실패",
             "returncode": result.returncode},
            [_block("compose_invalid", f"Compose 검증 실패: {detail or result.returncode}")])


def _plan_hash(service_id: str, definition: dict, service_dir: Path,
               project_name: str) -> str:
    payload = {
        "service_id": service_id,
        "definition": definition,
        "service_dir": str(service_dir),
        "project_name": project_name,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------- plan

def build_plan(db: Session, settings: Settings, *, definition: dict,
               service_id: str | None = None,
               deployment_path: str | None = None,
               runner: ComposeRunner | None = None,
               gateway: DockerGateway | None = None) -> dict:
    blocks: list[dict] = []
    warnings: list[dict] = []
    validation: dict[str, Any] = {}

    service_block = _dict(definition.get("service"))
    sid = service_id or service_block.get("id") or ""
    schema_errors = validate_schema(definition)
    validation["schema"] = {
        "status": "fail" if schema_errors else "pass",
        "errors": schema_errors,
    }
    if schema_errors:
        blocks.append(_block("schema_invalid",
                             f"service.yaml 스키마 검증 실패: {schema_errors[0]}"))
    valid_sid = bool(SERVICE_ID_RE.match(sid))
    if not valid_sid:
        blocks.append(_block("invalid_service_id",
                             "서비스 ID는 영문 소문자/숫자/하이픈이어야 합니다"))
    if sid in _HUB_SELF_NAMES or sid.startswith("hub-"):
        blocks.append(_block("hub_self_service", "Hub 자기 서비스 ID에는 배포할 수 없습니다"))

    service_dir = Path(settings.services_dir).expanduser().resolve()
    compose: dict = {}
    compose_file = str(_dict(definition.get("deployment")).get("compose_file") or "")
    project_name = sid
    compose_path = None
    if valid_sid:
        dir_ok = False
        try:
            service_dir = resolve_service_dir(settings, sid, deployment_path)
            dir_ok = True
        except HubError as exc:
            blocks.append(_block(exc.code or "invalid_deployment_path", str(exc.detail)))
            validation["compose_file"] = {"status": "fail", "detail": str(exc.detail)}
        if dir_ok:
            try:
                compose_path = _resolve_compose(service_dir, compose_file)
                compose = _load_compose(compose_path)
                validation["compose_file"] = {"status": "pass", "file": compose_file}
            except HubError as exc:
                blocks.append(_block(exc.code or "compose_invalid", str(exc.detail)))
                compose_path = None
                validation["compose_file"] = {"status": "fail", "detail": str(exc.detail)}
    else:
        validation["compose_file"] = {"status": "fail",
                                      "detail": "유효하지 않은 서비스 ID입니다"}

    if gateway is not None:
        status = gateway.status()
        validation["docker"] = {"status": "pass" if status.connected else "fail",
                                "server_version": status.server_version}
        if not status.connected:
            blocks.append(_block("docker_unavailable",
                                 "Docker에 연결할 수 없어 배포 계획을 확정할 수 없습니다"))

    if compose:
        project_name, project_blocks, project_warnings = _resolve_project_name(
            db, sid, definition, compose)
        blocks.extend(project_blocks)
        warnings.extend(project_warnings)

        security_validation, security_blocks, security_warnings = _check_compose_security(
            definition, compose, service_dir)
        validation["security"] = security_validation
        blocks.extend(security_blocks)
        warnings.extend(security_warnings)

        ports_validation, port_blocks, port_warnings = _check_ports(
            db, settings, sid, definition, compose, gateway=gateway,
            project_name=project_name)
        validation["ports"] = ports_validation
        blocks.extend(port_blocks)
        warnings.extend(port_warnings)

        env_validation, env_blocks, env_warnings = _check_env(definition, service_dir, compose)
        validation["env"] = env_validation
        blocks.extend(env_blocks)
        warnings.extend(env_warnings)

        resources = _check_resources(definition)
        validation["resources"] = resources
        warnings.extend(resources["warnings"])

        if compose_path is not None and runner is not None:
            compose_validation, compose_blocks = _compose_validation(
                runner, service_dir, compose_file, project_name)
            validation["compose"] = compose_validation
            blocks.extend(compose_blocks)
        else:
            validation["compose"] = {"status": "skipped",
                                     "detail": "docker compose 검증기를 사용할 수 없습니다"}
            blocks.append(_block("compose_validator_missing",
                                 "Compose 검증기를 사용할 수 없습니다"))

        changes, impact = _changes(db, sid, compose)
        data, data_warnings = _data(definition, compose)
        warnings.extend(data_warnings)
    else:
        project_name = sid
        changes, impact, data = [], {"restarts": [], "affects_existing": False}, []

    existing = db.get(Service, sid) is not None
    result = "ready" if not blocks else "blocked"
    return {
        "service_id": sid,
        "service_name": service_block.get("name"),
        "action": "update" if existing else "create",
        "deployment_path": str(service_dir),
        "compose_file": compose_file,
        "project_name": project_name,
        "validation": validation,
        "changes": changes,
        "ports": validation.get("ports", {}).get("items", []),
        "data": data,
        "impact": impact,
        "warnings": warnings,
        "blocked_reasons": blocks,
        "result": result,
        "ready": result == "ready",
        "requires_confirmation": True,
        "plan_hash": _plan_hash(sid, definition, service_dir, project_name),
        "generated_at": _now(),
    }


# ------------------------------------------------------------------ apply

def _upsert_service(db: Session, definition: dict, service_dir: Path) -> Service:
    service = _dict(definition.get("service"))
    deployment = _dict(definition.get("deployment"))
    source = _dict(definition.get("source"))
    sid = str(service.get("id"))
    svc = db.get(Service, sid)
    if svc is None:
        svc = Service(id=sid)
        db.add(svc)
    svc.name = str(service.get("name") or sid)
    svc.description = str(service.get("description") or "")
    svc.category = str(service.get("category") or "other")
    svc.status = "deploying"
    svc.repository_url = source.get("repository_url") or None
    svc.branch = source.get("branch") or None
    svc.deployment_type = str(deployment.get("type") or "docker-compose")
    svc.deployment_path = str(service_dir)
    svc.compose_file = str(deployment.get("compose_file") or "compose.yaml")
    svc.version = service.get("version")
    svc.documentation = service.get("documentation")
    svc.tags = list(service.get("tags") or [])
    svc.updated_at = utcnow()
    db.flush()

    existing_components = {c.name: c for c in svc.components}
    for comp in _list(definition.get("containers")):
        if not isinstance(comp, dict):
            continue
        name = str(comp.get("name"))
        row = existing_components.get(name)
        if row is None:
            row = ServiceComponent(service_id=sid, name=name)
            db.add(row)
        row.role = str(comp.get("role") or "other")
        row.required = bool(comp.get("required", True))
        row.description = str(comp.get("description") or "")

    existing_endpoints = {e.name: e for e in svc.endpoints}
    for ep in _list(definition.get("endpoints")):
        if not isinstance(ep, dict):
            continue
        name = str(ep.get("name"))
        row = existing_endpoints.get(name)
        if row is None:
            row = Endpoint(service_id=sid, name=name)
            db.add(row)
        row.type = str(ep.get("type") or "http")
        row.exposure = str(ep.get("exposure") or "internal")
        row.hostname = ep.get("hostname")
        row.host_port = ep.get("host_port")
        row.container = str(ep.get("container") or "")
        row.container_port = int(ep.get("container_port") or 0)
    db.flush()
    return svc


def _ensure_reservations(db: Session, settings: Settings, definition: dict,
                         compose: dict, service_id: str,
                         gateway: DockerGateway | None = None,
                         project_name: str = "") -> list[dict]:
    declared = _definition_ports(definition)
    published = _published_ports(compose)
    merged: dict[tuple[str, int], dict] = {}
    for item in declared + published:
        key = (item["protocol"], int(item["host_port"]))
        merged.setdefault(key, item)

    created: list[dict] = []
    bindings = _gateway_bindings(gateway)
    for (protocol, host_port), item in merged.items():
        existing = db.execute(select(PortReservation).where(
            PortReservation.protocol == protocol,
            PortReservation.host_port == host_port,
        )).scalar_one_or_none()
        if existing is not None:
            if existing.service_id != service_id:
                raise HubError(status_code=409,
                               detail=f"포트 {host_port}/{protocol}은 이미 "
                                      f"{existing.service_id}가 예약했습니다",
                               code="port_conflict")
            continue
        # DB 인벤토리가 오래된 경우: 같은 Compose 프로젝트가 이미 포트를
        # 점유하고 있다면 소켓 바인딩 검사 없이 예약을 기록한다(업데이트 경로).
        snap = bindings.get((protocol, host_port))
        if snap is not None and project_name and snap.compose_project == project_name:
            res = PortReservation(
                service_id=service_id, component=item.get("name") or item.get("service"),
                protocol=protocol, host_port=host_port, bind_addr="0.0.0.0",
                container_port=item.get("container_port"), exposure="host",
                state="reserved", created_at=_now())
            db.add(res)
            db.flush()
            created.append({"host_port": host_port, "protocol": protocol,
                            "reservation_id": res.id})
            continue
        try:
            res = portsvc.create_reservation(
                db, settings, service_id=service_id, host_port=host_port,
                protocol=protocol, bind_addr="0.0.0.0",
                container_port=item.get("container_port"),
                component=item.get("name") or item.get("service"),
                exposure="host", allow_in_use_service_id=service_id,
            )
        except portsvc.PortConflict as exc:
            raise HubError(status_code=409, detail=str(exc), code=exc.code) from exc
        created.append({"host_port": host_port, "protocol": protocol,
                        "reservation_id": res.id})
    db.flush()
    return created


def request_deployment(db: Session, settings: Settings, *, service_id: str,
                       actor: str, confirmed: bool,
                       runner: ComposeRunner,
                       gateway: DockerGateway) -> Deployment:
    if not SERVICE_ID_RE.match(service_id) or service_id in _HUB_SELF_NAMES \
            or service_id.startswith("hub-"):
        raise HubError(status_code=422,
                       detail="유효하지 않거나 배포할 수 없는 서비스 ID입니다",
                       code="invalid_service_id")
    if not settings.enable_deploy:
        raise HubError(
            status_code=503,
            detail="배포 기능이 잠겨 있습니다. HUB_ENABLE_DEPLOY=true와 docs/SECURITY.md를 확인하세요",
            code="deploy_disabled",
        )
    if not confirmed:
        raise HubError(status_code=422,
                       detail="위험 작업입니다. confirmed=true(CLI: --yes)로 승인해야 합니다",
                       code="confirmation_required")

    active = db.execute(select(Deployment).where(
        Deployment.service_id == service_id,
        Deployment.status.in_(ACTIVE_STATUSES),
    )).scalars().first()
    if active is not None:
        raise HubError(status_code=409,
                       detail=f"서비스 {service_id}의 배포가 이미 진행 중입니다: {active.id}",
                       code="deployment_in_progress")

    service_dir = resolve_service_dir(settings, service_id, None)
    definition = load_definition(service_dir / "service.yaml")
    plan = build_plan(db, settings, definition=definition, service_id=service_id,
                      deployment_path=str(service_dir), runner=runner, gateway=gateway)
    if plan["result"] != "ready":
        reasons = "; ".join(b["message"] for b in plan["blocked_reasons"][:3])
        raise HubError(status_code=422,
                       detail=f"배포 계획 검증 실패: {reasons}",
                       code="plan_blocked")

    svc = _upsert_service(db, definition, service_dir)
    created = _ensure_reservations(db, settings, definition, _load_compose(
        _resolve_compose(service_dir, str((definition.get("deployment") or {}).get(
            "compose_file") or ""))), service_id, gateway=gateway,
        project_name=str(plan.get("project_name") or ""))
    if created:
        plan["reservations_created"] = created

    dep = Deployment(
        id=f"dep-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-"
           f"{hashlib.sha256((service_id + _now()).encode()).hexdigest()[:6]}",
        service_id=service_id,
        status="queued",
        requested_by=actor,
        plan=plan,
        started_at=None,
        finished_at=None,
    )
    db.add(dep)
    db.flush()
    _add_step(db, dep.id, 1, "queued", "succeeded", "배포 요청 접수")
    record_audit(db, actor, "deployment.requested", target=service_id,
                 detail={"deployment_id": dep.id, "plan_hash": plan["plan_hash"]})
    db.commit()
    return dep


def _add_step(db: Session, deployment_id: str, seq: int, name: str, status: str,
              detail: str | None = None) -> DeploymentStep:
    row = db.execute(select(DeploymentStep).where(
        DeploymentStep.deployment_id == deployment_id,
        DeploymentStep.seq == seq,
    )).scalar_one_or_none()
    if row is None:
        row = DeploymentStep(deployment_id=deployment_id, seq=seq, name=name)
        db.add(row)
    row.name = name
    row.status = status
    row.detail = detail
    row.at = utcnow()
    db.flush()
    return row


def _fail(db: Session, dep: Deployment, message: str) -> None:
    dep.status = "failed"
    dep.error = _redact(message, 2000)
    dep.finished_at = utcnow()
    svc = db.get(Service, dep.service_id)
    if svc is not None:
        svc.status = "error"
        svc.updated_at = utcnow()
    record_event(db, "deployment.failed", f"배포 실패: {dep.service_id}",
                 severity="critical", service_id=dep.service_id,
                 detail={"deployment_id": dep.id, "error": dep.error}, dedupe_minutes=0)
    record_audit(db, dep.requested_by or "system", "deployment.failed",
                 target=dep.service_id,
                 detail={"deployment_id": dep.id, "error": dep.error})
    db.commit()


def run_deployment(deployment_id: str) -> None:
    """비동기 배포 실행기. BackgroundTasks에서 호출된다."""
    from ..db import get_session_factory
    from ..dependencies import get_compose_runner, get_gateway

    db = get_session_factory()()
    try:
        dep = db.get(Deployment, deployment_id)
        if dep is None or dep.status != "queued":
            return
        settings = _settings_from_db_module()
        runner = get_compose_runner()
        gateway = get_gateway()

        dep.status = "validating"
        dep.started_at = utcnow()
        _add_step(db, dep.id, 2, "validate", "running", "Compose/정책 재검증")
        db.commit()

        plan = dep.plan or {}
        service_dir = Path(plan.get("deployment_path") or "")
        compose_file = str(plan.get("compose_file") or "")
        definition = load_definition(service_dir / "service.yaml")
        current = build_plan(db, settings, definition=definition,
                             service_id=dep.service_id,
                             deployment_path=str(service_dir),
                             runner=runner, gateway=gateway)
        if current["result"] != "ready":
            reasons = "; ".join(b["message"] for b in current["blocked_reasons"][:3])
            _add_step(db, dep.id, 2, "validate", "failed", reasons)
            _fail(db, dep, f"검증 실패: {reasons}")
            return
        if current["plan_hash"] != plan.get("plan_hash"):
            _add_step(db, dep.id, 2, "validate", "failed", "계획 이후 정의가 변경되었습니다")
            _fail(db, dep, "계획 이후 service.yaml/Compose가 변경되었습니다. 다시 계획하세요")
            return
        _add_step(db, dep.id, 2, "validate", "succeeded", "검증 통과")

        dep.status = "running"
        _add_step(db, dep.id, 3, "deploy", "running", "docker compose up -d")
        db.commit()
        up = runner.up(str(service_dir), compose_file, str(plan.get("project_name") or ""))
        if not up.ok:
            detail = _redact(up.stderr or up.stdout, 1500)
            _add_step(db, dep.id, 3, "deploy", "failed", detail or f"exit {up.returncode}")
            _fail(db, dep, f"docker compose up 실패: {detail or up.returncode}")
            return
        _add_step(db, dep.id, 3, "deploy", "succeeded", "Compose 적용 완료")

        dep.status = "verifying"
        _add_step(db, dep.id, 4, "verify", "running", "헬스체크/포트 확인")
        db.commit()
        ok, detail = _healthcheck(definition, service_dir, compose_file,
                                  str(plan.get("project_name") or ""),
                                  gateway, settings)
        svc = db.get(Service, dep.service_id)
        if not ok:
            _add_step(db, dep.id, 4, "verify", "failed", detail)
            if svc is not None:
                svc.last_healthcheck_at = utcnow()
            _fail(db, dep, f"헬스체크 실패: {detail}")
            return
        _add_step(db, dep.id, 4, "verify", "succeeded", detail)
        dep.status = "succeeded"
        dep.error = None
        dep.finished_at = utcnow()
        if svc is not None:
            svc.status = "running"
            svc.last_deployed_at = dep.finished_at
            svc.last_healthcheck_at = dep.finished_at
            svc.updated_at = utcnow()
        record_event(db, "deployment.succeeded", f"배포 성공: {dep.service_id}",
                     service_id=dep.service_id,
                     detail={"deployment_id": dep.id}, dedupe_minutes=0)
        record_audit(db, dep.requested_by or "system", "deployment.succeeded",
                     target=dep.service_id, detail={"deployment_id": dep.id})
        db.commit()
    except Exception as exc:  # 실행기 오류가 서버 전체를 죽이지 않게 한다
        try:
            dep = db.get(Deployment, deployment_id)
            if dep is not None:
                _add_step(db, dep.id, 99, "error", "failed", _redact(str(exc), 1000))
                _fail(db, dep, f"배포 실행 중 오류: {exc}")
        except Exception:
            db.rollback()
    finally:
        db.close()


def recover_interrupted_deployments() -> int:
    """서버 재시작으로 실행 스레드가 사라진 active 배포를 failed로 정리한다.

    자동 재실행은 하지 않는다(중복/부분 적용 위험). 사용자가 다시 계획/승인한다.
    """
    from ..db import get_session_factory

    db = get_session_factory()()
    try:
        rows = list(db.execute(select(Deployment).where(
            Deployment.status.in_(ACTIVE_STATUSES))).scalars())
        for dep in rows:
            dep.status = "failed"
            dep.error = "서버 재시작으로 배포 작업이 중단되었습니다. 상태를 확인하고 다시 실행하세요."
            dep.finished_at = utcnow()
            svc = db.get(Service, dep.service_id)
            if svc is not None:
                svc.status = "error"
                svc.updated_at = utcnow()
            record_event(db, "deployment.interrupted",
                         f"배포 중단(서버 재시작): {dep.service_id}",
                         severity="warning", service_id=dep.service_id,
                         detail={"deployment_id": dep.id}, dedupe_minutes=0)
        if rows:
            db.commit()
        return len(rows)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _settings_from_db_module():
    from ..config import get_settings
    return get_settings()


def _norm(value: str | None) -> str:
    return (value or "").strip().lower()


def _matches(snap, name: str) -> bool:
    target = _norm(name)
    return target in {_norm(snap.compose_service), _norm(snap.name)} \
        or target in _norm(snap.name)


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _healthcheck(definition: dict, service_dir: Path, compose_file: str,
                 project_name: str, gateway: DockerGateway,
                 settings: Settings) -> tuple[bool, str]:
    compose_services: list[str] = []
    try:
        compose_services = list((_load_compose(service_dir / compose_file)
                                 .get("services") or {}).keys())
    except HubError:
        pass
    required = [str(c.get("name")) for c in _list(definition.get("containers"))
                if isinstance(c, dict) and c.get("required", True)]
    if not required or not any(name in compose_services for name in required):
        required = compose_services or required
    endpoint_ports = [
        int(ep["host_port"])
        for ep in _list(definition.get("endpoints"))
        if isinstance(ep, dict) and ep.get("exposure") == "host" and ep.get("host_port")
    ]
    check_ports = bool(settings.healthcheck_ports)
    deadline = time.monotonic() + max(0.0, float(settings.healthcheck_timeout))
    last = "컨테이너 상태를 확인하는 중입니다"

    while True:
        snaps = gateway.list_containers()
        if snaps is None:
            return False, "Docker에 연결할 수 없어 헬스체크를 수행하지 못했습니다"
        project = [s for s in snaps if s.compose_project == project_name]
        running = [s for s in project if s.state == "running"]
        missing = [name for name in required
                   if not any(_matches(s, name) and s.state == "running" for s in project)]
        unhealthy = [s.name for s in running if s.health == "unhealthy"]
        ports_ok = True
        if check_ports:
            ports_ok = all(_port_open("127.0.0.1", port) for port in endpoint_ports)
        if not missing and not unhealthy and ports_ok:
            return True, f"실행 중 {len(running)}개, 필수 구성요소 확인 완료"
        last = (f"필수 미실행: {', '.join(missing) if missing else '없음'}; "
                f"unhealthy: {', '.join(unhealthy) if unhealthy else '없음'}; "
                f"포트: {'OK' if ports_ok else '대기'}")
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(max(0.01, float(settings.healthcheck_interval)))


# --------------------------------------------------------------- read views

def public_deployment(dep: Deployment, include_steps: bool = True) -> dict:
    out = {
        "id": dep.id,
        "deployment_id": dep.id,
        "service_id": dep.service_id,
        "status": dep.status,
        "requested_by": dep.requested_by,
        "error": dep.error,
        "started_at": dep.started_at,
        "finished_at": dep.finished_at,
        "plan": dep.plan,
    }
    if include_steps:
        out["steps"] = _steps(dep.id)
    return out


def _steps(deployment_id: str) -> list[dict]:
    from ..db import get_session_factory
    db = get_session_factory()()
    try:
        rows = list(db.execute(select(DeploymentStep)
                               .where(DeploymentStep.deployment_id == deployment_id)
                               .order_by(DeploymentStep.seq)).scalars())
        return [{"seq": s.seq, "name": s.name, "status": s.status,
                 "detail": s.detail, "at": s.at} for s in rows]
    finally:
        db.close()


def deployment_logs(db: Session, deployment_id: str) -> dict:
    dep = db.get(Deployment, deployment_id)
    if dep is None:
        raise HubError(status_code=404, detail="배포 작업을 찾을 수 없습니다",
                       code="deployment_not_found")
    rows = list(db.execute(select(DeploymentStep)
                           .where(DeploymentStep.deployment_id == deployment_id)
                           .order_by(DeploymentStep.seq)).scalars())
    lines = [{"ts": s.at,
              "message": f"[{s.status}] {s.name}" + (f": {s.detail}" if s.detail else "")}
             for s in rows]
    if dep.error:
        lines.append({"ts": dep.finished_at or dep.started_at or _now(),
                      "message": f"[error] {dep.error}"})
    return {"lines": lines, "note": "deployment_steps 기반 기록입니다"}

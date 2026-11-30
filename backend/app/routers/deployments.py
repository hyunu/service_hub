"""Phase 3 배포 라우터 — 계획/실행/이력 (REQUIREMENTS §13)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..dependencies import get_compose_runner, get_gateway
from ..models import Deployment, Service
from ..security import HubError, require_auth, require_plan_access
from ..services import deployments as deploy

router = APIRouter(prefix="/deployments", tags=["deployments"])


class PlanRequest(BaseModel):
    service_definition: dict[str, Any] | None = None
    service_yaml: str | None = None
    service_id: str | None = None
    deployment_path: str | None = None


class DeploymentRequest(BaseModel):
    service_id: str = Field(min_length=1, max_length=64)
    confirmed: bool = False


def _resolve_definition(body: PlanRequest, db: Session) -> tuple[dict, str, str | None]:
    """요청에서 서비스 정의와 서비스 ID/배포 경로를 결정한다."""
    supplied = [bool(body.service_definition), bool(body.service_yaml)]
    if all(supplied):
        raise HubError(status_code=422,
                       detail="service_definition과 service_yaml 중 하나만 보내세요",
                       code="invalid_plan_request")
    settings = get_settings()
    if body.service_id and not deploy.SERVICE_ID_RE.match(body.service_id):
        raise HubError(status_code=422,
                       detail="서비스 ID는 영문 소문자/숫자/하이픈이어야 합니다",
                       code="invalid_service_id")
    svc = db.get(Service, body.service_id) if body.service_id else None

    if body.service_definition is not None:
        definition = body.service_definition
    elif body.service_yaml:
        try:
            definition = yaml.safe_load(body.service_yaml)
        except yaml.YAMLError as exc:
            raise HubError(status_code=422, detail=f"service.yaml 파싱 실패: {exc}",
                           code="invalid_service_yaml") from exc
        if not isinstance(definition, dict):
            raise HubError(status_code=422, detail="service.yaml 최상위는 객체여야 합니다",
                           code="invalid_service_yaml")
    elif body.service_id:
        path = (Path(svc.deployment_path) if svc is not None and svc.deployment_path
                else Path(settings.services_dir) / body.service_id)
        definition = deploy.load_definition(path / "service.yaml")
    else:
        raise HubError(status_code=422,
                       detail="service_definition, service_yaml, service_id 중 하나가 필요합니다",
                       code="invalid_plan_request")

    service_block = definition.get("service")
    sid = str((service_block.get("id") if isinstance(service_block, dict) else None)
              or body.service_id or "")
    if body.service_id and sid != body.service_id:
        raise HubError(status_code=422,
                       detail="service_id와 service_definition.service.id가 다릅니다",
                       code="service_id_mismatch")
    path = body.deployment_path
    if path is None and svc is not None:
        path = svc.deployment_path
    return definition, sid, path


@router.post("/plan")
def plan_deployment(body: PlanRequest, db: Session = Depends(get_db),
                    actor: dict = Depends(require_plan_access)):
    """상태를 바꾸지 않는 배포 계획. 루프백에서는 세션 없이 허용된다."""
    definition, sid, path = _resolve_definition(body, db)
    return deploy.build_plan(
        db, get_settings(), definition=definition, service_id=sid,
        deployment_path=path, runner=get_compose_runner(), gateway=get_gateway(),
    )


@router.post("", status_code=202)
def create_deployment(body: DeploymentRequest, background: BackgroundTasks,
                      db: Session = Depends(get_db),
                      actor: dict = Depends(require_auth)):
    """승인된 배포를 비동기로 실행한다. HUB_ENABLE_DEPLOY=true가 필요하다."""
    dep = deploy.request_deployment(
        db, get_settings(), service_id=body.service_id,
        actor=actor.get("username") or "unknown",
        confirmed=body.confirmed,
        runner=get_compose_runner(), gateway=get_gateway(),
    )
    background.add_task(deploy.run_deployment, dep.id)
    return {
        "id": dep.id,
        "deployment_id": dep.id,
        "service_id": dep.service_id,
        "status": dep.status,
        "plan": dep.plan,
        "next": f"GET /api/v1/deployments/{dep.id}",
    }


@router.get("")
def list_deployments(service_id: str | None = None, limit: int = 100,
                     db: Session = Depends(get_db),
                     actor: dict = Depends(require_auth)):
    stmt = select(Deployment)
    if service_id:
        stmt = stmt.where(Deployment.service_id == service_id)
    rows = list(db.execute(stmt.order_by(Deployment.started_at.desc(),
                                         Deployment.id.desc())
                           .limit(max(1, min(limit, 500)))).scalars())
    return {"items": [{
        "id": d.id, "deployment_id": d.id, "service_id": d.service_id,
        "status": d.status, "requested_by": d.requested_by, "error": d.error,
        "started_at": d.started_at, "finished_at": d.finished_at,
    } for d in rows]}


@router.get("/{deployment_id}")
def get_deployment(deployment_id: str, db: Session = Depends(get_db),
                   actor: dict = Depends(require_auth)):
    dep = db.get(Deployment, deployment_id)
    if dep is None:
        raise HubError(status_code=404, detail="배포 작업을 찾을 수 없습니다",
                       code="deployment_not_found")
    return deploy.public_deployment(dep, include_steps=True)


@router.get("/{deployment_id}/logs")
def deployment_logs(deployment_id: str, db: Session = Depends(get_db),
                    actor: dict = Depends(require_auth)):
    return deploy.deployment_logs(db, deployment_id)

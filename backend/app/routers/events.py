"""이벤트/감사 로그 라우터."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AuditLog, Event
from ..security import require_auth

router = APIRouter(tags=["events"], dependencies=[Depends(require_auth)])


@router.get("/events")
def list_events(severity: str | None = None, service_id: str | None = None,
                limit: int = 100, db: Session = Depends(get_db)):
    stmt = select(Event)
    if severity:
        stmt = stmt.where(Event.severity == severity)
    if service_id:
        stmt = stmt.where(Event.service_id == service_id)
    rows = list(db.execute(stmt.order_by(Event.id.desc()).limit(min(limit, 500))).scalars())
    return {"items": [{"id": e.id, "ts": e.ts, "severity": e.severity, "kind": e.kind,
                       "service_id": e.service_id, "container_id": e.container_id,
                       "message": e.message, "detail": e.detail} for e in rows]}


@router.get("/audit-logs")
def list_audit_logs(limit: int = 100, db: Session = Depends(get_db)):
    rows = list(db.execute(select(AuditLog).order_by(AuditLog.id.desc())
                           .limit(min(limit, 500))).scalars())
    return {"items": [{"id": a.id, "ts": a.ts, "actor": a.actor, "action": a.action,
                       "target": a.target, "detail": a.detail} for a in rows]}

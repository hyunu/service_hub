"""외부 대시보드용 읽기 전용 API (REQUIREMENTS §10, §15.20 확장).

외부 대시보드가 한 번의 호출로 호스트 부하/상태/허브 요약을 받을 수 있게 한다.
- ``GET /dashboard/summary`` : 실시간 호스트 CPU/메모리/디스크/네트워크 + 허브/서비스/컨테이너 상태
- ``GET /dashboard/history`` : 모니터가 기록한 호스트 샘플 추이 (그래프용)

규칙:
- 조회 전용. API 키(읽기 scope 포함) 또는 세션으로 인증한다.
- 미지원/수집 실패 지표는 ``null`` (N/A) — 0으로 대체하지 않는다.
- 시각은 ISO 8601(UTC)로 반환한다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import Container, Event, ResourceSample, Service, Setting
from ..security import HubError, require_auth
from ..services.resource import CpuSustainTracker, collect_host, evaluate_thresholds

router = APIRouter(prefix="/dashboard", tags=["dashboard"],
                   dependencies=[Depends(require_auth)])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _networks(host) -> list[dict] | None:
    if host is None or host.net_ifaces is None:
        return None
    out = []
    for ni in host.net_ifaces:
        out.append({
            "name": ni.get("name") or ni.get("iface"),
            "iface": ni.get("iface") or ni.get("name"),
            "rx_bps": ni.get("rx_bps"),
            "tx_bps": ni.get("tx_bps"),
            "rx_total_bytes": ni.get("rx_bytes") or ni.get("rx_total_bytes"),
            "tx_total_bytes": ni.get("tx_bytes") or ni.get("tx_total_bytes"),
            "errors": ni.get("errors"),
        })
    return out


def _thresholds(settings) -> dict:
    return {
        "cpu_warn_pct": settings.cpu_warn_pct,
        "cpu_crit_pct": settings.cpu_crit_pct,
        "cpu_sustain_seconds": settings.cpu_sustain_seconds,
        "mem_warn_pct": settings.mem_warn_pct,
        "mem_crit_pct": settings.mem_crit_pct,
        "disk_warn_pct": settings.disk_warn_pct,
        "disk_crit_pct": settings.disk_crit_pct,
    }


@router.get("/summary")
def dashboard_summary(request: Request, db: Session = Depends(get_db)):
    """외부 대시보드용 단일 스냅샷 (실시간 호스트 지표 + 허브/서비스 요약)."""
    settings = get_settings()
    host = None
    collect_error = None
    try:
        host = collect_host()
    except Exception as exc:  # noqa: BLE001 — 실패 유형만 노출하고 null 로 응답한다
        collect_error = type(exc).__name__

    warnings: list[dict] = []
    if host is not None:
        tracker = CpuSustainTracker(warn_pct=settings.cpu_warn_pct,
                                    crit_pct=settings.cpu_crit_pct,
                                    sustain_seconds=settings.cpu_sustain_seconds,
                                    interval=settings.monitor_interval)
        tracker.add(host.cpu_percent or 0.0)
        warnings = evaluate_thresholds(host, settings, tracker)

    containers = list(db.execute(select(Container)).scalars())
    services = list(db.execute(select(Service)).scalars())
    docker_row = db.get(Setting, "docker")
    monitor_row = db.get(Setting, "last_monitor_ok_at")
    events = list(db.execute(select(Event).order_by(Event.id.desc()).limit(10)).scalars())

    svc_items = []
    for svc in services:
        rows = [c for c in containers if c.service_id == svc.id]
        running = sum(1 for c in rows if c.state == "running")
        svc_items.append({
            "id": svc.id,
            "name": svc.name,
            "status": svc.status,
            "category": svc.category,
            "version": svc.version,
            "containers": {"total": len(rows), "running": running,
                           "stopped": len(rows) - running},
            "last_deployed_at": svc.last_deployed_at,
        })
    svc_items.sort(key=lambda x: x["id"])

    temperature = host.temperature_c if host else None
    deploy_enabled, _deploy_reason = settings.deploy_gate()
    return {
        "generated_at": _now_iso(),
        "hub": {
            "name": settings.name,
            "version": getattr(request.app, "version", None),
            "api_prefix": "/api/v1",
            "monitor": {
                "state": "ok" if monitor_row else "never_run",
                "last_ok_at": monitor_row.value.get("at") if monitor_row else None,
                "interval_seconds": settings.monitor_interval,
            },
            "deploy": {
                "enabled": deploy_enabled,
                "auto_rollback": settings.deploy_auto_rollback,
            },
        },
        "host": {
            "hostname": host.hostname if host else None,
            "os": host.os_name if host else None,
            "kernel": host.kernel if host else None,
            "booted_at": host.boot_at if host else None,
            "uptime_seconds": host.uptime_seconds if host else None,
            "uptime_human": host.uptime_human if host else None,
        },
        "cpu": {
            "percent": host.cpu_percent if host else None,
            "cores": host.cpu_cores if host else None,
            "per_core": host.cpu_per_core if host else None,
            "load_avg": host.load_avg if host else None,
            "temperature_c": temperature,
        },
        "memory": {
            "total_mb": host.mem_total_mb if host else None,
            "used_mb": host.mem_used_mb if host else None,
            "available_mb": host.mem_available_mb if host else None,
            "percent": host.mem_percent if host else None,
            "swap_used_mb": host.swap_used_mb if host else None,
            "swap_total_mb": host.swap_total_mb if host else None,
        },
        "disk": {
            "total_gb": host.disk_root_total_gb if host else None,
            "used_gb": host.disk_root_used_gb if host else None,
            "percent": host.disk_root_percent if host else None,
            "root_total_gb": host.disk_root_total_gb if host else None,
            "root_used_gb": host.disk_root_used_gb if host else None,
            "root_percent": host.disk_root_percent if host else None,
            "filesystems": host.disk_filesystems if host else None,
        },
        "network": {"interfaces": _networks(host)},
        "warnings": warnings,
        "thresholds": _thresholds(settings),
        "docker": docker_row.value if docker_row else {"connected": False},
        "counts": {
            "services": len(services),
            "containers_total": len(containers),
            "containers_running": sum(1 for c in containers if c.state == "running"),
            "containers_stopped": sum(1 for c in containers if c.state != "running"),
            "orphans": sum(1 for c in containers if c.management_state == "unmanaged"),
        },
        "services": svc_items,
        "recent_events": [
            {"id": e.id, "ts": e.ts, "severity": e.severity, "kind": e.kind,
             "service_id": e.service_id, "container_id": e.container_id,
             "message": e.message}
            for e in events
        ],
        "collect_error": collect_error,
    }


@router.get("/history")
def dashboard_history(limit: int = Query(default=120, ge=1, le=10000),
                      minutes: int | None = Query(default=None, ge=1, le=10080),
                      fields: str | None = Query(default=None, max_length=500),
                      db: Session = Depends(get_db)):
    """호스트 자원 샘플 추이 (오래된 → 최신 순).

    ``net_rx_bytes``/``net_tx_bytes`` 는 누적 카운터다. 사용률(bps)은 연속 샘플의
    차이를 시간으로 나눠 계산한다. 값이 없는 지표는 null(N/A)이다.
    ``fields`` 로 필요한 필드만 콤마 구분으로 받을 수 있다 (``ts`` 는 항상 포함).
    """
    settings = get_settings()
    selected: set[str] | None = None
    if fields:
        requested = [f.strip() for f in fields.split(",") if f.strip()]
        allowed = {
            "ts", "cpu_percent", "mem_used_mb", "mem_total_mb", "mem_percent",
            "swap_used_mb", "disk_used_gb", "disk_total_gb", "disk_percent",
            "load_avg", "net_rx_bytes", "net_tx_bytes",
        }
        unknown = [f for f in requested if f not in allowed]
        if not requested or unknown:
            raise HubError(status_code=422,
                           detail=f"알 수 없는 필드입니다: {unknown} "
                                  f"(가능: {sorted(allowed)})",
                           code="invalid_fields")
        selected = set(requested) | {"ts"}

    stmt = select(ResourceSample).where(ResourceSample.scope == "host")
    if minutes is not None:
        since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        stmt = stmt.where(ResourceSample.ts >= since)
    rows = list(db.execute(stmt.order_by(ResourceSample.id.desc()).limit(limit)).scalars())
    rows.reverse()

    samples = []
    for row in rows:
        extras = row.extras or {}
        mem_total = row.mem_limit_mb
        mem_percent = None
        if row.mem_used_mb is not None and mem_total:
            mem_percent = round(row.mem_used_mb / mem_total * 100, 1)
        samples.append({
            "ts": row.ts,
            "cpu_percent": row.cpu_percent,
            "mem_used_mb": row.mem_used_mb,
            "mem_total_mb": mem_total,
            "mem_percent": mem_percent,
            "swap_used_mb": extras.get("swap_used_mb"),
            "disk_used_gb": extras.get("disk_used_gb"),
            "disk_total_gb": extras.get("disk_total_gb"),
            "disk_percent": extras.get("disk_percent"),
            "load_avg": extras.get("load_avg"),
            "net_rx_bytes": row.net_rx_bytes,
            "net_tx_bytes": row.net_tx_bytes,
        })

    if selected is not None:
        samples = [{k: v for k, v in s.items() if k in selected} for s in samples]

    return {
        "generated_at": _now_iso(),
        "interval_seconds": settings.monitor_interval,
        "limit": limit,
        "minutes": minutes,
        "fields": sorted(selected) if selected is not None else None,
        "count": len(samples),
        "samples": samples,
        "note": "샘플은 오래된 순이며, net_*_bytes 는 누적 카운터다. 미지원 지표는 null(N/A).",
    }

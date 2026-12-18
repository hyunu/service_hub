"""외부 대시보드 API 테스트 — 요약/추이/인증/수집 실패(null) 규칙."""
from __future__ import annotations

from conftest import mutate


def test_dashboard_summary_shape(client):
    r = client.get("/api/v1/dashboard/summary")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["generated_at"]
    for key in ("hub", "host", "cpu", "memory", "disk", "network",
                "warnings", "thresholds", "docker", "counts", "services",
                "recent_events", "collect_error"):
        assert key in d, f"{key} 누락"
    assert d["cpu"]["cores"] >= 1
    assert d["memory"]["total_mb"] > 0
    assert d["hub"]["name"]
    assert d["hub"]["monitor"]["interval_seconds"] >= 1
    assert "services" in d["counts"] and "orphans" in d["counts"]


def test_dashboard_accepts_read_only_api_key(client):
    r = mutate(client, "POST", "/api/v1/apikeys",
               json={"name": "external-dashboard", "scopes": ["read"]})
    assert r.status_code == 201, r.text
    key = r.json()["key"]
    client.cookies.clear()   # 세션 제거 — API 키 경로 검증
    r2 = client.get("/api/v1/dashboard/summary", headers={"X-API-Key": key})
    assert r2.status_code == 200
    r3 = client.get("/api/v1/dashboard/history?limit=2", headers={"X-API-Key": key})
    assert r3.status_code == 200


def test_dashboard_summary_nulls_when_collect_fails(client, monkeypatch):
    def boom():
        raise RuntimeError("collect failed")

    monkeypatch.setattr("app.routers.dashboard.collect_host", boom)
    d = client.get("/api/v1/dashboard/summary").json()
    assert d["collect_error"] == "RuntimeError"
    assert d["cpu"]["percent"] is None
    assert d["cpu"]["cores"] is None
    assert d["memory"]["percent"] is None
    assert d["disk"]["percent"] is None
    assert d["host"]["hostname"] is None
    assert d["network"]["interfaces"] is None


def test_dashboard_history_samples(client):
    client.app.state.monitor.run_once()
    r = client.get("/api/v1/dashboard/history?limit=5&minutes=60")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["count"] == len(d["samples"]) >= 1
    sample = d["samples"][-1]
    for key in ("ts", "cpu_percent", "mem_used_mb", "mem_total_mb", "mem_percent",
                "disk_used_gb", "disk_total_gb", "disk_percent", "load_avg",
                "net_rx_bytes", "net_tx_bytes"):
        assert key in sample, f"{key} 누락"
    assert sample["ts"]
    # 잘못된 쿼리 파라미터는 422
    assert client.get("/api/v1/dashboard/history?limit=0").status_code == 422
    assert client.get("/api/v1/dashboard/history?minutes=0").status_code == 422


def test_dashboard_history_fields_filter(client):
    client.app.state.monitor.run_once()
    d = client.get("/api/v1/dashboard/history?limit=2&fields=ts,cpu_percent,mem_percent").json()
    assert d["fields"] == ["cpu_percent", "mem_percent", "ts"]
    assert set(d["samples"][-1]) == {"ts", "cpu_percent", "mem_percent"}
    assert client.get("/api/v1/dashboard/history?fields=nope").status_code == 422
    assert client.get("/api/v1/dashboard/history?limit=10000").status_code == 200

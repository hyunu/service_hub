# 외부 대시보드용 API

N100의 CPU/메모리 로드, 디스크·네트워크, 허브/서비스/컨테이너 상태를 **외부 대시보드**에서
읽기 전용으로 조회하는 API다. 모든 응답은 JSON이며 시각은 ISO 8601(UTC)이다.

- Base URL (tailnet): `http://100.85.245.79:8420/api/v1`
- OpenAPI: `http://100.85.245.79:8420/docs` (`/openapi.json`)
- 인증: API 키 (`X-API-Key: hub_...` 또는 `Authorization: Bearer hub_...`)
- 조회만 필요하면 대시보드 **Settings → API 키**에서 `읽기 전용(read)` 키를 발급한다.
- 미지원/수집 실패 지표는 **`null`(N/A)** 이다. `0`으로 해석하지 않는다.

```bash
curl -sS "http://100.85.245.79:8420/api/v1/dashboard/summary" \
  -H "X-API-Key: hub_..."
```

---

## 1. `GET /dashboard/summary` — 단일 스냅샷

실시간 호스트 지표(`psutil` 0.1초 샘플링 1회)와 허브/서비스/컨테이너 요약을 한 번에 반환한다.
폴링 주기 5~15초 권장.

| 영역 | 필드 |
|---|---|
| `generated_at` | 응답 생성 시각 (ISO 8601) |
| `hub` | `name`, `version`, `api_prefix`, `monitor{state,last_ok_at,interval_seconds}`, `deploy{enabled,auto_rollback}` |
| `host` | `hostname`, `os`, `kernel`, `booted_at`, `uptime_seconds`, `uptime_human` |
| `cpu` | `percent`(전체 사용률 %), `cores`, `per_core[]`, `load_avg[]`(1/5/15분), `temperature_c`(가능 시) |
| `memory` | `total_mb`, `used_mb`, `available_mb`, `percent`, `swap_used_mb`, `swap_total_mb` |
| `disk` | `total_gb`, `used_gb`, `percent`, `root_*`, `filesystems[]` |
| `network` | `interfaces[]{name,iface,rx_bps,tx_bps,rx_total_bytes,tx_total_bytes,errors}` |
| `warnings` | 현재 임계값 기준 경고 목록 (`level`, `resource`, `message`) |
| `thresholds` | CPU/메모리/디스크 주의·위험 임계값 |
| `docker` | Docker 연결 상태 (`connected`, `server_version`, `error`, `checked_at`) |
| `counts` | `services`, `containers_total`, `containers_running`, `containers_stopped`, `orphans` |
| `services[]` | `id`, `name`, `status`, `category`, `version`, `containers{total,running,stopped}`, `last_deployed_at` |
| `recent_events[]` | 최근 이벤트 10건 (`id`, `ts`, `severity`, `kind`, `service_id`, `container_id`, `message`) |
| `collect_error` | 호스트 수집 실패 시 예외 타입 이름, 성공 시 `null` |

예시(일부):

```json
{
  "generated_at": "2026-12-18T01:00:00.123456+00:00",
  "hub": {
    "name": "N100 Service Hub",
    "version": "0.1.0",
    "api_prefix": "/api/v1",
    "monitor": {"state": "ok", "last_ok_at": "2026-12-18T00:59:50+00:00", "interval_seconds": 15},
    "deploy": {"enabled": true, "auto_rollback": true}
  },
  "host": {"hostname": "n100-pve-dev", "os": "Linux", "kernel": "6.8.0", "booted_at": "...", "uptime_seconds": 123456.0, "uptime_human": "1 days 10 hours 17 min"},
  "cpu": {"percent": 12.4, "cores": 8, "per_core": [10.0, "..."], "load_avg": [0.42, 0.31, 0.28], "temperature_c": null},
  "memory": {"total_mb": 32768.0, "used_mb": 9417.6, "available_mb": 20000.0, "percent": 28.7, "swap_used_mb": 0.0, "swap_total_mb": 0.0},
  "disk": {"total_gb": 78.2, "used_gb": 46.0, "percent": 58.8, "filesystems": ["..."]},
  "network": {"interfaces": [{"name": "eth0", "rx_bps": 1024.0, "tx_bps": 512.0, "rx_total_bytes": 123, "tx_total_bytes": 456, "errors": 0}]},
  "warnings": [],
  "counts": {"services": 6, "containers_total": 18, "containers_running": 18, "containers_stopped": 0, "orphans": 0},
  "services": [{"id": "flow-plan", "name": "Flow Plan", "status": "healthy", "containers": {"total": 2, "running": 2, "stopped": 0}, "last_deployed_at": "..."}],
  "collect_error": null
}
```

> `per_core`, `load_avg`, `temperature_c`, 스왑, 파일시스템 목록은 환경에 따라 `null` 또는 빈 목록일 수 있다.

---

## 2. `GET /dashboard/history` — 호스트 자원 추이

모니터가 주기적으로 기록한 호스트 샘플을 그래프용으로 반환한다.

| 쿼리 | 기본 | 범위 | 설명 |
|---|---|---|---|
| `limit` | 120 | 1~10000 | 최근 N개 샘플 (24시간 @15초=5760 → 10000이면 충분) |
| `minutes` | 없음 | 1~10080 | 최근 N분 이내만 필터 (1440 = 24시간) |
| `fields` | 전체 | 콤마 구분 | 반환 필드 선택 예: `ts,cpu_percent,mem_percent` (`ts` 항상 포함) |

```bash
# 24시간 CPU/메모리 시계열만
curl -sS "http://100.85.245.79:8420/api/v1/dashboard/history?minutes=1440&limit=10000&fields=ts,cpu_percent,mem_percent" \
  -H "X-API-Key: hub_..."
```

MCP 도구로도 제공된다:
- `hub_dashboard_summary()`
- `hub_dashboard_history(minutes=1440, limit=10000, fields=["ts","cpu_percent","mem_percent"])`

응답: `generated_at`, `interval_seconds`, `limit`, `minutes`, `count`, `samples[]`.
샘플은 **오래된 → 최신** 순이며 각 항목은:

`ts`, `cpu_percent`, `mem_used_mb`, `mem_total_mb`, `mem_percent`,
`swap_used_mb`, `disk_used_gb`, `disk_total_gb`, `disk_percent`, `load_avg`,
`net_rx_bytes`, `net_tx_bytes`.

- `net_rx_bytes`/`net_tx_bytes`는 **누적 카운터**다. 사용률(bps)은 연속 샘플의
  차이를 시간으로 나눠 계산한다: `(bytes[i] - bytes[i-1]) / (ts[i]-ts[i-1])`.
- 샘플 간격은 `interval_seconds`(모니터 주기)와 실제 수집 시각(`ts`)을 따른다.
- 미지원 지표는 `null`.

---

## 3. 기존 상세 API (함께 제공)

| 경로 | 내용 |
|---|---|
| `GET /resources/host` | 호스트 상세 + 최근 120 샘플 + 수집 오류 (프런트엔드 계약 포함) |
| `GET /resources/containers` | 실행 중 컨테이너별 실시간 CPU/메모리/네트워크/블록 I/O (`stats_many`) |
| `GET /resources/services` | 서비스별 CPU/메모리 집계 |
| `GET /resources/warnings` | 임계값 경고 + 적용 중 임계값 |
| `GET /system/status` | 경량 상태 (counts/monitor/warnings) |
| `GET /system/overview` | 개요 (서버/리소스/counts/최근 이벤트) |
| `GET /system/capabilities` | 게이트/키 scope/포트 대역/기능 활성화 상태 |
| `GET /system/settings` | 설정(임계값/모니터 주기 등) |
| `GET /services` · `/containers` · `/ports` · `/orphans` | 레지스트리/인벤토리/포트/미관리 목록 |
| `GET /events` · `/audit-logs` · `/deployments` | 이벤트/감사/배포 이력 |

컨테이너/서비스 실시간 자원(`/resources/containers`, `/resources/services`)은
`docker stats` 수집 때문에 약 1~2초 걸린다. 요약 화면은 `/dashboard/summary`를 쓰고,
상세 표나 Top 차트를 열 때 호출하는 것을 권장한다.

---

## 4. 브라우저 대시보드에서 직접 호출 (CORS)

다른 Origin의 브라우저(예: `https://dash.example.ts.net` 또는 N100의 다른 포트)에서
`fetch`로 직접 호출하려면 허용 Origin을 서버에 등록한다.

`.env`:
```bash
HUB_CORS_ORIGINS=["https://dash.example.ts.net","http://100.85.245.79:50123"]
```
적용: `.env` 수정 후 `backend` 재생성(`docker compose up -d backend`).
현재 미들웨어는 `allow_credentials=True`, `allow_methods=["*"]`, `allow_headers=["*"]`이므로
`X-API-Key` 헤더와 `GET`이 허용된다. (Origin을 와일드카드로 열기보다 필요한 Origin만 나열한다.)

서버 측 프록시(같은 대시보드 백엔드에서 호출)를 쓰면 CORS 설정이 필요 없다.

```js
const res = await fetch("http://100.85.245.79:8420/api/v1/dashboard/summary", {
  headers: { "X-API-Key": "hub_..." },
});
const s = await res.json();
renderCpu(s.cpu.percent, s.memory.percent, s.disk.percent);
```

---

## 5. 보안 / 운영

- 대시보드용으로는 **읽기 전용(`read`) API 키**를 따로 발급하고, 대시보드에 키가
  노출되는 공개 페이지라면 서버 측 프록시 뒤에 둔다. 폐기 즉시 차단된다.
- API는 tailnet 바인드 전제다. 공인 인터넷에 직접 노출하지 않는다.
- 비밀값/시크릿은 응답에 포함되지 않는다 (`docker`는 연결 상태만, `recent_events`는 메시지).
- 폴링은 `summary` 5~15초, `history` 15~60초를 권장한다. `summary`는 호출마다
  `collect_host()`가 0.1초 샘플링을 1회 수행한다.
- 401/403이면 키 상태/scope를 확인한다. 키는 헤더로만 보내고 URL 쿼리에 넣지 않는다.

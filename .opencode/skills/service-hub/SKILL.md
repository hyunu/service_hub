---
name: Service Hub
description: N100 Service Hub를 안전하게 조회·운영하는 방법. 서버/서비스 상태 확인, 서비스 조회·검증, 포트 예약, 미관리 컨테이너 확인, 신규 서비스 배포 준비에 사용한다. Use when checking hub status, services, ports, resources, orphans, or preparing a service deployment in this repository.
---

# Service Hub 사용 스킬

N100 Service Hub는 Docker Compose 기반 서비스를 **읽기 전용으로 보호**하면서 등록·모니터링·표준 배포를 제공하는 관리 플랫폼이다. 이 스킬은 Hub를 CLI/API로 사용할 때의 표준 절차와 절대 규칙을 정의한다.

## 언제 사용하나

- 서버/서비스/포트/자원/미관리 컨테이너 현황을 확인할 때
- `service.yaml`을 검증하거나 신규 서비스를 등록·배포할 준비를 할 때
- 장애 상황에서 현재 상태와 로그를 수집할 때

## 절대 규칙 (위반 금지)

1. **Docker를 직접 조작하지 않는다.** `docker rm/stop/restart/compose down`, `docker system prune`, `docker volume prune` 등을 실행하지 않는다. 모든 Docker 접근은 Hub API/CLI를 통한다.
2. **기존 서비스 보호가 최우선.** 컨테이너/볼륨/이미지/네트워크/포트 매핑 변경, 기존 설정 파일 수정은 사용자의 **명시적 승인** 없이는 금지.
3. **배포는 기본적으로 잠겨 있다.** 실행기는 구현됐지만 `HUB_ENABLE_DEPLOY=false`(기본값)에서는 `hub deploy apply`/`POST /api/v1/deployments`가 503으로 거부된다. 잠금 해제와 실제 실행은 사용자 승인 + `docs/SECURITY.md` 확인 후에만.
   - 실행에는 세션/CSRF가 필요하다: `hub auth login --username <admin>` 후 `--yes`.
   - 자동 롤백은 없다. 실패 시 상태만 기록하고 사용자에게 보고한다.
4. **임의 셸/명령 실행 API를 만들거나 우회하지 않는다.**
5. **시크릿을 다루지 않는다.** `.env` 값, `*_PASSWORD`/`*_TOKEN`/`*_KEY`를 읽거나 출력·커밋하지 않는다. `service.yaml`에는 시크릿 이름(`security.required_env`)만 기록한다.
6. **상태를 추측하지 않는다.** "컨테이너가 있으니 정상"이 아니다. 조회 결과의 `null`은 N/A로 다루고 0으로 대체하지 않는다.

## 0. 도구 선택 — MCP 우선

OpenCode에 `service-hub` MCP가 연결되어 있으면 **읽기 작업은 MCP 도구를 우선** 사용한다.

| 작업 | MCP 도구 |
|---|---|
| 전체 상태 | `hub_status` |
| 서비스 목록/상세 | `list_services`, `get_service` |
| 포트 현황/가용 후보 | `list_ports`, `find_available_ports` |
| 미관리 컨테이너 | `list_orphans` |
| 자원 | `get_resources` |
| 로그 | `get_logs` |

- Code Mode에서는 `tools["service-hub"].hub_status(...)` 형태로 호출한다.
- MCP는 **읽기 전용**이다. 포트 예약/서비스 변경/배포 도구는 없다. 계획/실행은 `hub deploy plan|apply` 또는 승인된 웹 UI를 사용한다.
- MCP가 연결 오류를 반환하면 Hub 실행 여부와 `HUB_URL`(기본 `http://127.0.0.1:8420/api/v1`)을 확인한다. Hub가 N100 루프백에만 있으면 SSH 터널이 필요하다.
- MCP를 사용할 수 없을 때만 아래 `hub` CLI를 사용한다.

## 접속 / 환경

- 기본 API: `http://127.0.0.1:8420/api/v1`
- CLI: `hub` (환경변수 `HUB_URL` 또는 `hub --url <base>`)
- 로컬 개발 기동 (저장소 루트에서):

```bash
cd backend && uv run uvicorn app.main:app --port 8420
```

- **읽기(GET)는 루프백 바인드(`HUB_BIND=127.0.0.1`)에서만 인증 없이 허용**된다. 변경 작업(예약/등록/연결)은 세션 쿠키 + `X-CSRF-Token`이 필요하므로 원칙적으로 **웹 UI**에서 수행하거나 로그인 세션을 사용한다.

## 1. 먼저 현재 상태를 확인한다 (읽기 전용)

배포/변경 전에는 항상 이 순서로 수집한다. AI/자동화는 `--json`을 사용한다.

```bash
hub status --json
hub port list --json
hub resource --json
hub orphan list --json
```

- `hub status`는 Docker 연결 여부, running/stopped/orphan 수, 모니터 상태를 보여준다.
- Docker가 `DISCONNECTED`면 상태를 알 수 없으므로 성공으로 간주하지 않는다.

## 2. 서비스 조회 / 검증

```bash
hub service list --category web --json
hub service show <service-id> --json
hub logs <service-id> --tail 100 --json
hub service validate /srv/services/<service-id>
```

- `validate`는 `schemas/service.schema.v1.json` 기준 검증이며, 실패 시 종료 코드 4.
- `logs`는 마스킹된 범위에서만 확인하고 시크릿을 그대로 인용하지 않는다.

## 3. 포트 선정 — 5만번대(50000–59999) 필수

신규 서비스의 호스트 포트는 **50000–59999**에서만 할당한다. 8000번대 등 다른 범위를 임의로 고르지 않는다.

```bash
# 항상 5만번대를 명시한다 (백엔드 기본 스캔 범위도 50000–59999).
hub port available --count 5 --range 50000-59999 --json
```

- 후보를 받은 뒤 **예약(reservation)을 먼저** 한다. 예약은 인증이 필요하므로 웹 UI(Ports & Routing) 또는 로그인 세션 + `X-CSRF-Token`으로 `POST /api/v1/ports/reservations`를 호출한다.
- `exposure` 선택: DB/캐시 등 내부 구성요소는 `internal`(호스트 포트 미할당), 공개 웹은 `proxy` 우선, 직접 노출은 `host`.
- `22`(SSH)와 `8420`(관리 UI)은 사용 금지. 이미 점유된 포트는 절대 변경·재할당하지 않는다.
- **예약 성공 ≠ 실제 바인딩.** 배포 후 `hub port list --json`으로 50000번대 바인딩을 확인한다.
- 같은 포트를 중복 사용하지 않도록 `hub port list --json`의 `state`(`conflict`, `in_use_unreserved`)를 먼저 확인한다.
- 50000–59999는 OS ephemeral port 범위와 겹칠 수 있다. 바인딩에 실패하면 다른 후보를 예약하고, 기존 포트를 임의로 바꾸지 않는다.

## 4. 신규 서비스 배포 절차 (Phase 3)

1. 위 1~3으로 현재 상태·가용 포트 확인.
2. 템플릿 복사: `cp -r templates/sample-app /srv/services/<service-id>`
3. `service.yaml` 작성. `service.id`는 소문자/숫자/하이픈, 스키마 버전 1.
4. 검증: `hub service validate /srv/services/<service-id>`
5. **배포 계획**: `hub deploy plan /srv/services/<service-id>/service.yaml --json`
   - `result`가 `ready`인지, `blocked_reasons`가 비었는지 확인한다.
   - 포트는 50000–59999만 허용된다. 예약이 없으면 apply가 충돌 재검사 후 자동 예약한다.
   - `privileged`, Docker 소켓 마운트, host network, 민감 경로 마운트, DB 포트 노출은 차단된다.
6. **인증**: `hub auth login --username <admin>` (변경 작업은 세션 + CSRF 필요).
7. **사용자 승인 후에만** 실행:
   ```bash
   hub deploy apply <service-id> --yes --wait
   ```
   `HUB_ENABLE_DEPLOY=true`가 아니면 503 `deploy_disabled`로 거부된다.
8. 배포 후 검증:
   ```bash
   hub deploy logs <deployment-id>
   hub service show <service-id> --json
   hub status --json
   ```
   헬스체크 실패 시 `failed`로 기록되며 자동 롤백되지 않는다. Traefik 자동 라우팅은 미구현이므로 `exposure: proxy`는 수동 확인한다.

## 5. API를 직접 쓸 때

- Base: `/api/v1`, 오류 본문은 `{"detail": ..., "code": ...}`.
- 읽기: GET은 루프백에서 무인증 가능.
- 변경: `POST`/`PATCH`/`DELETE`는 로그인 세션 + `X-CSRF-Token` 필요, 없으면 401/403.
- 주요 읽기 엔드포인트: `GET /system/status`, `/system/overview`, `/services`, `/services/{id}`, `/services/{id}/logs`, `/containers`, `/orphans`, `/ports`, `/ports/available`, `/resources/host`, `/resources/containers`, `/events`, `/audit-logs`, `/deployments`, `/deployments/{id}`, `/deployments/{id}/logs`.
- 배포 계획: `POST /deployments/plan` (상태 변경 없음, 루프백 무인증 허용).
- 배포 실행: `POST /deployments` `{service_id, confirmed:true}` — `HUB_ENABLE_DEPLOY=true` + 세션/CSRF 필요.
- `DELETE /services/{id}`는 **관리 DB 레코드만** 삭제하며 컨테이너/볼륨은 건드리지 않는다. 그래도 승인 없이 호출하지 않는다.

## 6. CLI 종료 코드

| 코드 | 의미 |
|---|---|
| 0 | 성공 |
| 1 | 일반 오류 |
| 2 | 사용법 오류 |
| 3 | 백엔드 연결 불가 |
| 4 | 백엔드가 거부(검증/충돌/잠금) |
| 5 | 리소스 없음 |

## 7. 문제 발생 시

1. 즉시 변경 작업을 멈춘다.
2. `hub status --json`과 관련 로그를 수집한다.
3. 임의 복구 명령을 실행하지 말고, 영향받는 서비스와 데이터 위험도를 정리해 사용자에게 보고한다.
4. 기존 서비스 영향 가능성이 있으면 배포/재시작을 제안하지 않는다.

## 참고 문서 (필요 시 읽기)

- 배포/운영 규칙: `AI-OPERATIONS.md`
- 저장소 규칙: `AGENTS.md`
- 요구사항: `docs/REQUIREMENTS.md`
- 보안/위험 모델: `docs/SECURITY.md`
- 현재 구현 범위: `docs/IMPLEMENTATION-STATUS.md`

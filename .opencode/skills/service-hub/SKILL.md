---
name: Service Hub
description: N100 Service Hub의 MCP/CLI로 서비스 조회, service.yaml 검증, 소스 업로드, 배포 계획/실행/롤백, 접속 정보 확인을 수행한다. N100 Service Hub 작업, 배포, 포트/서비스 상태 확인, 배포 실패 분석에 사용한다.
---

# Service Hub (N100)

N100 Service Hub는 Docker Compose 서비스를 **등록·검증·배포·관찰**하는 관리 시스템이다.
이 스킬은 MCP 도구를 우선 사용하고, 없을 때만 `hub` CLI를 쓰는 표준 절차를 정의한다.

## 0. 먼저 이해할 것

- 허브는 **N100 서버의 `/srv/services/<service-id>`** 를 빌드/실행한다.
  로컬 PC의 소스는 먼저 서버로 올려야 한다(`hub_service_sync_source` 또는 REST 업로드).
- MCP 서버(`mcp-server/`)는 **기존 REST API만 호출**한다. 임의 셸 실행 도구는 없다.
- MCP는 두 모드다.
  - **remote HTTP** (N100 상주): `http://100.85.245.79:8422/mcp`, 요청마다 `X-API-Key`.
  - **local stdio**: 호출자 PC의 `mcp-server/`를 직접 실행. 로컬 소스 업로드 가능.
- 배포는 `HUB_ENABLE_DEPLOY` 게이트와 `confirmed=true`를 **우회할 수 없다**.
- 자동 롤백은 **직전 성공 배포 스냅샷**만 사용한다. DB/볼륨 데이터는 롤백하지 않는다.

### 현재 N100 기준값 (2026-12-01 확인)

| 항목 | 값 |
|---|---|
| API | `http://100.85.245.79:8420/api/v1` (tailnet 전용) |
| MCP | `http://100.85.245.79:8422/mcp` (tailnet 전용, `X-API-Key`) |
| 배포 작업 디렉터리 | `/srv/services` (`HUB_DEPLOY_WORKDIR`) |
| 배포 게이트 | `HUB_ENABLE_DEPLOY=true` |
| 소스 업로드 | `HUB_ENABLE_SOURCE_UPLOAD=true` |
| 자동 롤백 | `HUB_DEPLOY_AUTO_ROLLBACK=true` |
| 허용 목록 | 비움(전체 허용) |
| 보호 대상 | `HUB_PROTECTED_PROJECTS=infra`, `HUB_PROTECTED_CONTAINERS=assetnest` |

> 값은 바뀔 수 있다. 배포 전에 반드시 `hub_capabilities`로 실제 게이트/scope/포트 대역을 확인한다.
> `HUB_SERVICES_DIR`가 아니라 **`HUB_DEPLOY_WORKDIR`** 가 실제 작업 디렉터리 변수다.

## 1. 절대 규칙 (위반 금지)

1. **Docker를 직접 조작하지 않는다.** `docker rm/stop/restart`, `docker compose down -v`,
   `docker system prune`, `docker volume prune` 등을 실행하지 않는다.
2. **허브 자신과 보호 대상을 건드리지 않는다.** `hub-backend`, `hub-frontend`,
   `service-hub` 프로젝트, `com.hub.self`, `HUB_PROTECTED_*`(현재 `infra`, `assetnest`)는
   사용자 승인 없이 중지/삭제/재생성/보호 해제하지 않는다.
3. **기존 서비스 보호.** 기존 컨테이너/볼륨/네트워크/포트 매핑 변경, 기존 설정 수정은
   사용자의 명시적 승인 없이는 금지한다.
4. **시크릿을 다루지 않는다.** `.env`, API 키, `*_PASSWORD`/`*_TOKEN`/`*_KEY` 값을
   출력·채팅·로그·커밋에 남기지 않는다. `service.yaml`에는 `required_env` **이름만** 적는다.
   API 키는 `~/.config/n100-hub/api-key`(0600)에서 읽되 값을 출력하지 않는다.
5. **위험 작업은 `confirmed=true`가 필수다.** 배포/롤백/중지/재시작/덮어쓰기 전에
   `hub_deploy_plan` 결과가 `READY`인지, `impact`가 비었는지 확인한다.
6. **성공을 추측하지 않는다.** `hub_deploy_status`, `hub_service_get`,
   `hub_service_access`, 로그로 확인하기 전에는 성공으로 보고하지 않는다.
7. **API 키 권한을 확인한다.** `read`만 있으면 변경/배포는 403이다.
   키가 없으면 사용자에게 발급을 요청하고, 키 값을 채팅에 받지 않는다.

## 2. 도구 선택

### 2.1 MCP가 연결된 경우 (우선)

MCP 도구는 `{"ok": true, "data": ...}` 또는
`{"ok": false, "error": ..., "code": ..., "status": ...}` 를 반환한다.

| 용도 | 도구 |
|---|---|
| 배포 전 필수 안내 | `hub_deployment_guide` |
| 게이트/scope/포트 대역/업로드 | `hub_capabilities` |
| 상태 | `hub_status`, `hub_services_list`, `hub_service_get`, `hub_service_access` |
| 컨테이너/미관리 | `hub_containers_list`, `hub_orphans_list`, `hub_orphans_attach` |
| 포트 | `hub_ports_list`, `hub_ports_available`, `hub_port_reserve`, `hub_port_release` |
| 로그 | `hub_service_logs` |
| 정의/등록 | `hub_service_spec_guide`, `hub_service_validate`, `hub_service_scaffold` |
| 레지스트리 | `hub_service_register`(신규), `hub_service_apply`(갱신) |
| 소스 | `hub_service_sync_source` (local MCP만 호출자 PC 경로 가능) |
| 엔드포인트 인증 메타데이터 | `hub_service_set_endpoint_auth` |
| 배포 | `hub_deploy_plan`, `hub_deploy_apply`, `hub_deploy_status`, `hub_deployments_list` |
| 롤백/운영 | `hub_deploy_rollback`, `hub_service_stop`, `hub_service_restart` |

- 배포/재배포 전에는 **항상 `hub_deployment_guide`를 먼저 호출**한다.
- 리소스 `hub://guides/deployment`, 프롬프트 `deploy_service(service_id)`도 같은 가이드를 제공한다.
- Code Mode에서는 `tools["n100-service-hub"].hub_capabilities(...)` 형태로 호출한다.

### 2.2 MCP가 없을 때 (CLI)

```bash
export HUB_URL=http://100.85.245.79:8420/api/v1
# 키 값을 echo하지 않는다. CLI가 HUB_API_KEY를 읽는다.
export HUB_API_KEY="$(cat ~/.config/n100-hub/api-key)"

hub status --json
hub service list --json
hub port available --count 5 --range 50000-50099 --json
hub service validate /srv/services/<service-id>
hub deploy plan /srv/services/<service-id>/service.yaml --json
hub deploy apply <service-id> --yes
hub deploy status <deployment-id>
```

## 3. 표준 배포 워크플로

```text
0) hub_deployment_guide / hub_capabilities
1) hub_service_spec_guide
2) hub_ports_available → (필요 시 hub_port_reserve)
3) hub_service_scaffold (신규) 또는 기존 디렉터리 사용
4) hub_service_validate
5) hub_service_register (신규) 또는 hub_service_apply (갱신)
6) hub_service_sync_source (local) 또는 REST 업로드 (remote)
7) hub_deploy_plan → READY, impact 비어 있음
8) hub_deploy_apply(service_id, confirmed=true)
9) hub_deploy_status → succeeded
10) hub_service_get / hub_service_access / hub_service_logs
11) 실패 시 자동 롤백 확인 또는 hub_deploy_rollback(confirmed=true)
```

### 3.1 신규 서비스

1. `hub_service_spec_guide`로 형식을 확인한다.
2. `hub_ports_available(count=5, range="50000-50099")`로 후보를 받고
   `hub_port_reserve`로 예약한다. **50000–59999만 host 노출 가능**하다.
3. `hub_service_scaffold(service_id, service_yaml, compose_yaml)`로
   `/srv/services/<id>/{service.yaml,compose.yaml}`를 만든다.
   기존 디렉터리를 덮어쓸 때는 `overwrite=true` + `confirm=<service_id>`가 필요하다.
4. `hub_service_validate(spec)`로 스키마를 검증한다.
5. `hub_service_register(spec, deployment_path="/srv/services/<id>")`로 DB에 등록한다.
6. 소스를 올린다(§4).
7. `hub_deploy_plan(spec)` → `READY` 확인.
8. `hub_deploy_apply(service_id, confirmed=true)`.
9. `hub_deploy_status`가 `succeeded`인지 확인하고 `hub_service_access`로 URL/인증/health를 확인한다.

### 3.2 기존 서비스 갱신

- `hub_service_apply(service_id, spec)`를 사용한다. (`register`의 409 중복을 피한다)
- 런타임은 바뀌지 않는다. 실제 반영은 `hub_service_sync_source` → `hub_deploy_plan` → `hub_deploy_apply`.
- 기존 서비스의 포트/볼륨/네트워크 변경은 사용자 승인 없이 하지 않는다.

### 3.3 롤백/중지/재시작

- 실패 시 `HUB_DEPLOY_AUTO_ROLLBACK=true`이면 직전 성공 스냅샷으로 자동 복구된다.
  응답의 `auto_rolled_back`, `auto_rollback`, `auto_rollback_error`를 확인한다.
- 자동 복구가 불가능하면 `hub_deploy_rollback(deployment_id, confirmed=true)`.
- `hub_service_stop` / `hub_service_restart`는 `confirmed=true`가 필요하고,
  보호 대상이 포함되면 아무것도 변경하지 않고 403으로 거부된다.
- 롤백도 새 배포 레코드/감사 로그로 남는다. DB/볼륨은 롤백 대상이 아니다.

## 4. 소스 동기화 (SSH 불필요)

| 모드 | 방법 |
|---|---|
| local stdio MCP | `hub_service_sync_source(service_id, path)` — 호출자 PC 경로 업로드 |
| remote HTTP MCP | `POST /api/v1/services/<id>/source`에 tar.gz 업로드 |
| 수동 | 서버에서 `git pull` 또는 rsync/scp (승인 필요) |

- `hub_service_sync_source`는 **MCP 서버 프로세스가 실행 중인 머신의 파일만** 읽는다.
  원격 HTTP MCP는 N100의 파일만 읽으므로, 호출자 PC 소스는 로컬 MCP 또는 REST 업로드를 쓴다.
- 기본 제외: `.git`, `node_modules`, `.venv`, `__pycache__`, `.pytest_cache`, `.DS_Store`.
- 업로드는 **덮어쓰기만** 하며 파일 삭제는 반영하지 않는다.
- `.env`/`*.pem`/`*.key`는 업로드 시 `0600`으로 저장된다. 값은 절대 출력하지 않는다.
- 쓰기 권한 오류(`409 source_write_forbidden`) 시:
  ```bash
  sudo chmod -R g+rwX /srv/services
  # 또는 sudo chown -R 10001:10001 /srv/services/<id>
  ```
  백엔드는 uid **10001 / gid 10001(hubdeploy)** 로 실행된다.

REST 업로드 예:

```bash
KEY="$(cat ~/.config/n100-hub/api-key)"
tar -czf /tmp/svc.tgz -C /path/to/project .
curl -sS -X POST http://100.85.245.79:8420/api/v1/services/<id>/source \
  -H "X-API-Key: $KEY" -H "Content-Type: application/gzip" \
  --data-binary @/tmp/svc.tgz
```

## 5. service.yaml 규칙

- `schema_version: 1`, `service.id`는 `^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$`.
- `deployment.compose_file`은 서비스 디렉터리 기준 상대 경로.
- `containers[].name`은 **compose.yaml의 services 이름과 정확히 일치**해야 한다.
- `endpoints[].exposure`:
  - `host`: `host_port` 필수, **50000–59999만 허용**.
  - `proxy`: `hostname` 필수. Traefik/프록시 구성은 별도 확인.
  - `internal`: 호스트 포트 없음. DB/캐시는 internal.
- `security.required_env`에는 **이름만** 적는다. 값은 `/srv/services/<id>/.env`(0600/660)에 둔다.
- 인증은 값이 아니라 참조만 기록한다:
  ```yaml
  auth:
    type: basic
    credentials_ref: 1password://n100/my-app/basic
    hint: 운영자에게 자격 증명 요청
  ```
- `endpoints[].health_path`, `api_base_path`, `docs_url`, `bind_addr`는 소비자(AI/앱)가
  접속 경로를 추측하지 않도록 기록한다. 실제 접속 정보는 `hub_service_access`로 확인한다.

## 6. 오류 대응

| 코드/증상 | 의미/조치 |
|---|---|
| `401 unauthorized` | API 키 없음/오타/폐기/만료. 키 재발급, 값을 출력하지 않는다 |
| `403 insufficient_scope` | `read` 키. `write`/`deploy`/`*` scope 재발급 필요 |
| `503 deploy_disabled` | `HUB_ENABLE_DEPLOY=false`. AI가 임의로 켜지 말고 사용자에게 보고 |
| `403 service_not_allowed` | `HUB_DEPLOY_ALLOWED_SERVICES` 목록 밖. 사용자 승인 필요 |
| `409 already_exists` | 서비스 디렉터리 존재. `overwrite=true` + `confirm=<id>` |
| `409 plan_not_ready` | 포트/env/compose 문제. `impact` 확인 후 수정 |
| `413 source_too_large` | 200MB 초과. 제외 패턴 추가 |
| `409 source_write_forbidden` | `/srv/services` 권한. `g+rwX` 또는 uid 10001 |
| `403 protected_container` | 허브 자신/보호 대상. 사용자 승인 없이 해제 금지 |
| 원격 모드 sync 실패 | 원격 MCP는 N100 파일만 읽음. local MCP 또는 REST 업로드 |
| MCP 도구가 안 보임 | 클라이언트 재시작, `/mcp` 경로, tailnet, API 키 확인 |

## 7. 참고 문서 (권위 순)

1. `docs/MCP.md` — MCP 설치/도구/워크플로
2. `docs/AI-ONBOARDING.md` — API 키/온보딩/실패 매트릭스
3. `docs/UNATTENDED-DEPLOY.md` — 무인 배포/자동 롤백/권한
4. `docs/SERVICE-YAML.md` — service.yaml 전체 필드/검증 규칙
5. `AI-OPERATIONS.md` — 배포 운영 규칙/보호 대상/금지 작업
6. `docs/SECURITY.md` — API 키/소스 업로드/무인 배포 통제

## 8. 절대 하지 말 것 (요약)

- `docker` 직접 조작, `docker compose down -v`, prune.
- `hub-backend`/`hub-frontend`/`service-hub`/`com.hub.self`/`HUB_PROTECTED_*` 조작.
- 기존 서비스의 포트/볼륨/네트워크 변경을 승인 없이 수행.
- API 키/`.env` 값을 채팅·로그·커밋에 출력.
- `confirmed=true` 없이 배포/롤백/중지/재시작.
- `hub_deploy_plan`이 `READY`가 아닌데 `hub_deploy_apply` 호출.

# SECURITY (Phase 0)

## 위험 모델

관리 시스템은 Docker 소켓에 접근한다. Docker 소켓 접근은 사실상 root 권한이므로, 소켓 접근 주체를 최소화하는 것이 핵심 방어다.

## 권한 분리 구조

```
[브라우저/CLI/AI 도구]
        │ HTTPS(내부망) + 세션
        ▼
[backend (FastAPI)] ── 소켓 접근 주체 #1 (모니터링/인벤토리 전용, 읽기 우선)
        │
        ▼ (검증된 배포 작업만, 내부 IPC)
[runner (배포 실행기)] ── 소켓 접근 주체 #2 (compose up/down 제한 작업만)
        │
        ▼
[기존 서비스 컨테이너들 — 절대 소켓 미마운트]
```

- 프런트엔드 정적 파일은 backend가 서빙. 별도 프런트엔드 컨테이너에 소켓을 마운트하지 않는다.
- runner는 `docker compose up -d --remove-orphans`(범위 제한), `compose config` 검증, `compose pull`만 허용. 임의 셸 명령 API 없음.

## 통제 목록 (§15 대응)

| # | 통제 | 구현 위치 | Phase |
|---|---|---|---|
| 1 | 대시보드 인증 | 세션 쿠키(HttpOnly, SameSite=Strict) + bcrypt | 1 |
| 2 | 초기 관리자 구성 | 최초 기동 시 설정 마법사. 기본 비밀번호 없음 | 1 |
| 3 | 하드코딩 비밀번호 금지 | 환경변수/DB 해시만. 문서화된 기본값 없음 | 1 |
| 4 | 비밀 마스킹 | API/CLI/로그 응답에서 `*_PASSWORD`, `*_TOKEN`, `*_KEY` 형태 값 마스킹 | 1 |
| 5 | 소켓 미마운트(프런트엔드) | 단일 백엔드 구조로 구조적 보장 | 1 |
| 6 | 허용 작업만 API | `deployments.py` + `ComposeRunner` 화이트리스트 | 3 (구현) |
| 7 | 임의 셸 API 금지 | API에 shell 엔드포인트 없음, `shell=False` 고정 인자 | 1~3 (구현) |
| 8 | 위험 작업 승인 | `HUB_ENABLE_DEPLOY=true` + `confirmed=true` + 세션/CSRF | 3 (구현) |
| 9 | 감사 로그 | audit_logs 테이블, 배포 요청/성공/실패 기록 | 1~3 (구현) |
| 10 | 내부망 기본 | bind 127.0.0.1 기본, `HUB_BIND_ADDR`로 변경. compose에 방화벽 안내 | 1 |
| 11 | CSRF/주입 방어 | SameSite 쿠키 + CSRF 토큰, Pydantic 검증, 매개변수화 | 1 |
| 12 | env 격리 | 서비스 env 조회 API 미제공. `.env` 직접 읽기 금지(파일 이름만 노출) | 1~2 |
| 13 | Git에 시크릿 금지 | .gitignore, pre-commit 안내 (문서화) | 1 |
| 14 | 외부 미노출 | 설치 시 바인드 주소/포트 경고, publish 정책 검사 | 1~2 |

## 배포 실행기 통제 (Phase 3 구현)

- 기본값은 `HUB_ENABLE_DEPLOY=false`. 이 값이 false이면 `POST /deployments`는 503
  `deploy_disabled`로 거부된다. `POST /deployments/plan`은 상태를 바꾸지 않으므로 허용된다.
- 실행 요청은 인증 세션 + CSRF + `confirmed=true`(CLI `--yes`)를 모두 요구한다.
- 배포 경로는 `HUB_SERVICES_DIR/<service_id>`로 고정한다. `deployment_path`가 이 경로와
  다르면 거부하며, Compose 파일은 서비스 디렉터리 내 상대 파일명만 허용한다.
- Compose 사전 검증에서 다음을 차단한다: `privileged`, `network_mode: host`,
  `pid/ipc: host`, Docker 소켓 마운트, 민감한 호스트 경로 마운트, `include/extends`,
  서비스 디렉터리를 벗어나는 build context, database/cache 구성요소의 호스트 포트 노출.
- 기존 컨테이너의 Compose 프로젝트를 재사용한다. 같은 프로젝트를 다른 서비스나
  미관리 컨테이너가 사용 중이면 배포를 차단한다. Hub 자기 프로젝트는 대상에서 제외한다.
- 실행은 `docker compose -p <project> -f <file> config --quiet`와
  `up -d --remove-orphans` 두 가지뿐이다. `down -v`, prune, 임의 명령은 제공하지 않는다.
  `subprocess`는 `shell=False`, 고정 인자, 타임아웃으로 실행한다.
- 배포 후 컨테이너 상태와 호스트 포트를 확인한다. 실패 시 `failed`로 기록하며
  **자동 롤백은 수행하지 않는다**. DB 스키마/볼륨 변경은 수동 복구 대상이다.
- Traefik 라우팅 자동 구성은 아직 구현하지 않았다. `exposure: proxy`는 수동 설정/확인이 필요하다.

## 추가 통제

- 로그인 실패 제한(분당 5회, 잠금 5분).
- 모든 API 오류 응답에 Docker 소켓 경로, 호스트 파일 경로 등 내부 정보 미포함.
- 배포 실행기는 작업 디렉터리 외 경로 접근 불가(경로 정규화 + 서비스 루트 제한).
- service.yaml에 시크릿 필드 자체를 금지(스키마 검증 단계에서 차단).

## 수용 불가 구조 (명시)

Docker SDK가 backend 프로세스에 직접 연결하므로, backend 취약점은 Docker 전체 권한으로 이어질 수 있다. 최소 권한 달성은 별도의 rootless Docker 또는 cgroup 격리로만 가능하며, 이 단계(개인 서버, 단일 운영자)에서는 **위험을 수용하고 문서화**한다. N100 운영 시 방화벽으로 관리 포트를 외부 차단할 것.

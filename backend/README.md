# backend/README.md — N100 Service Hub 백엔드

FastAPI + SQLite 기반 관리 API. 읽기 전용 인벤토리/모니터링 위에 Phase 3 배포
계획·실행기가 추가되었다. 실제 배포는 **`HUB_ENABLE_DEPLOY=true` + `confirmed=true` +
세션/CSRF**가 모두 있어야 하며 기본값은 잠금(`false`)이다.

## 실행

```bash
cd backend
uv sync
HUB_DB_PATH=../data/hub.db HUB_STATUS_CACHE=../data/status.json \
  uv run uvicorn app.main:app --port 8420
```

- API 문서(OpenAPI): http://127.0.0.1:8420/docs , 스키마: `/openapi.json`
- 헬스체크: `/healthz`
- 최초 실행 시 `/api/v1/setup/status`가 `setup_required: true` → 관리자 생성 필요
  (기본 비밀번호 없음)

## 테스트

```bash
uv run pytest                 # 전체
uv run pytest tests/test_protection.py -v   # §19.6 기존 서비스 보호 테스트
```

보호 테스트는 실제 Docker 데몬에 `hubtest-protect` 컨테이너를 만들어 읽기 전용 수집이
컨테이너/포트/볼륨/네트워크를 변경하지 않음을 검증한다. 데몬이 없으면 skip된다 —
**skip은 서버 검증 성공이 아니다.**

## 구조

```
app/
├── main.py          앱 팩토리, 라우터 등록, lifespan(모니터)
├── config.py        HUB_* 설정
├── db.py            SQLite(WAL) 엔진/세션
├── models.py        §16 테이블
├── docker_client.py Docker 접근 단일 통로 + 제한된 ComposeRunner + Fake 게이트웨이
├── dependencies.py  게이트웨이/ComposeRunner 주입
├── security.py      인증/세션/CSRF/마스킹
├── monitor.py       백그라운드 폴링 (15s) + status.json 캐시
├── services/        inventory, ports, resource, events, deployments
├── routers/         auth, system, services, containers, ports, resources, events, deployments
└── schemas/         service.schema.v1.json 패키지 사본
```

## 안전 제약

- Docker 변경 경로는 `docker_client.ComposeRunner` 하나뿐이며 `docker compose config/up`만
  실행한다. `shell=False`, 고정 인자, 타임아웃을 사용하고 `down -v`/prune은 없다.
- 배포는 `HUB_SERVICES_DIR/<service_id>` 밖의 경로를 거부하고, Compose의 `privileged`,
  host network, Docker 소켓/민감 경로 마운트, DB 호스트 포트 노출을 차단한다.
- `HUB_ENABLE_DEPLOY=false`에서는 실행 API가 503 `deploy_disabled`로 거부된다.
  계획 API는 상태 변경이 없어 허용된다.
- 임의 셸 실행 엔드포인트가 없다.
- 서비스 삭제는 DB 레코드만 지우고 `runtime_unchanged: true`를 반환한다.
- 헬스체크 실패 시 `failed`로 기록하며 자동 롤백하지 않는다.

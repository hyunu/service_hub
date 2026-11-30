# Service Hub MCP (read-only)

N100 Service Hub API를 OpenCode 같은 MCP 클라이언트에 **읽기 전용 도구**로 노출하는 서버입니다.
Docker를 직접 조작하지 않고, 포트 예약·서비스 수정·배포를 수행하지 않습니다.

## 도구

| 도구 | 설명 |
|---|---|
| `hub_status` | Hub/Docker/모니터/서버 상태 |
| `list_services` | 등록 서비스 목록 (`search`, `status`, `category`) |
| `get_service` | 서비스 상세 |
| `list_ports` | 포트 레지스트리 |
| `find_available_ports` | 가용 포트 후보 (기본 `50000-59999`) |
| `list_orphans` | 미관리 컨테이너 |
| `get_resources` | 호스트 CPU/메모리/디스크/경고 |
| `get_logs` | 서비스 로그 (`tail` 1–1000) |

## 설정

Hub API 주소는 `HUB_URL` 환경변수로 지정합니다. 기본값은
`http://127.0.0.1:8420/api/v1`입니다.

```bash
# 로컬 개발
cd backend && uv run uvicorn app.main:app --port 8420

# MCP 서버 (stdio)
cd mcp && uv sync
HUB_URL=http://127.0.0.1:8420/api/v1 ./run.sh
```

Hub가 N100에서만 루프백으로 실행 중이라면 SSH 터널을 먼저 연다.

```bash
ssh -N -L 8420:127.0.0.1:8420 <user>@<N100-IP>
```

## OpenCode 등록

```bash
opencode mcp add service-hub \
  --env HUB_URL=http://127.0.0.1:8420/api/v1 \
  -- /절대/경로/service_hub/mcp/run.sh
opencode mcp list
```

Code Mode에서는 `tools["service-hub"].hub_status(...)` 형태로 호출된다.

## 안전 규칙

- 이 서버는 GET 요청만 보낸다. 포트 예약/서비스 변경/배포 도구는 의도적으로 없다.
- Docker 소켓에 직접 접근하지 않는다.
- 배포 계획/실행은 `hub deploy plan|apply` 또는 승인된 웹 UI를 사용한다. 이 MCP로 우회할 수 없다.
- Hub가 응답하지 않으면 도구는 연결 오류와 확인 방법을 반환한다.

## 테스트

```bash
cd mcp && uv run pytest
```

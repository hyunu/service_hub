"""hub — N100 Service Hub CLI.

Exit codes:
  0 success
  1 generic error
  2 usage error (bad arguments)
  3 backend unreachable
  4 request rejected by backend (validation/conflict)
  5 resource not found
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

PROG = "hub"
DEFAULT_BASE = "http://127.0.0.1:8420/api/v1"
SCHEMA_URL_PATH = "/../schemas/service.schema.v1.json"

EXIT_OK = 0
EXIT_ERR = 1
EXIT_USAGE = 2
EXIT_UNREACHABLE = 3
EXIT_REJECTED = 4
EXIT_NOTFOUND = 5


class CliError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_ERR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def base_url() -> str:
    return os.environ.get("HUB_URL", DEFAULT_BASE).rstrip("/")


# ------------------------------------------------------------- session ----

def session_path() -> Path:
    return Path(os.environ.get("HUB_SESSION_FILE", "~/.config/hub/session.json")).expanduser()


def load_session() -> dict[str, Any]:
    path = session_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_session(data: dict[str, Any]) -> None:
    path = session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(path, 0o600)


def clear_session() -> None:
    try:
        session_path().unlink()
    except FileNotFoundError:
        pass


def _session_for_base() -> dict[str, Any]:
    data = load_session()
    if data.get("base_url") and data["base_url"] != base_url():
        return {}
    return data


def api(path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
    url = f"{base_url()}{path}"
    session = _session_for_base()
    cookies = session.get("cookies") or {}
    headers: dict[str, str] = {}
    if method not in ("GET", "HEAD", "OPTIONS"):
        csrf = session.get("csrf")
        if csrf:
            headers["X-CSRF-Token"] = str(csrf)
    try:
        with httpx.Client(cookies=cookies, timeout=10.0) as client:
            resp = client.request(method, url, json=payload, headers=headers)
            new_cookies = {c.name: c.value for c in client.cookies.jar}
    except httpx.HTTPError as exc:
        raise CliError(
            f"Service Hub에 연결할 수 없습니다: {url}\n"
            f"  원인: {exc}\n"
            f"  확인: 백엔드 실행 여부와 HUB_URL 환경변수를 확인하세요.",
            EXIT_UNREACHABLE,
        ) from exc
    if new_cookies and new_cookies != cookies:
        session.update({"base_url": base_url(), "cookies": new_cookies})
        save_session(session)
    if resp.status_code == 401:
        hint = "`hub auth login`으로 로그인하거나 루프백/SSH 터널로 접속하세요."
        raise CliError(f"{_detail(resp)}\n  {hint}", EXIT_REJECTED)
    if resp.status_code == 404:
        raise CliError(_detail(resp), EXIT_NOTFOUND)
    if resp.status_code >= 400:
        raise CliError(_detail(resp), EXIT_REJECTED)
    if not resp.content:
        return None
    return resp.json()


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and "detail" in body:
            code = body.get("code")
            prefix = f"[{code}] " if code else ""
            return f"{prefix}{body['detail']} (HTTP {resp.status_code})"
    except ValueError:
        pass
    return f"HTTP {resp.status_code}: {resp.text[:300]}"


# ---------------------------------------------------------------- output ----

def emit(data: Any, as_json: bool, render) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        render(data)


def fmt_ts(value: str | None) -> str:
    return value if value else "-"


# ---------------------------------------------------------------- commands --

def cmd_status(args: argparse.Namespace) -> None:
    data = api("/system/status")

    def render(d: dict[str, Any]) -> None:
        docker = d.get("docker", {})
        mon = d.get("monitor", {})
        srv = d.get("server", {})
        print(f"Hub          : {d.get('hub_name', 'N100 Service Hub')}")
        print(f"Server       : {srv.get('hostname', '?')} ({srv.get('os', '?')})")
        print(f"Uptime       : {srv.get('uptime_human', '?')}")
        if docker.get("connected"):
            print(f"Docker       : connected ({docker.get('server_version', '?')})")
        else:
            print("Docker       : DISCONNECTED (상태를 확인할 수 없음)")
        print(f"Running      : {d.get('counts', {}).get('containers_running', '?')}")
        print(f"Stopped      : {d.get('counts', {}).get('containers_stopped', '?')}")
        print(f"Unmanaged    : {d.get('counts', {}).get('orphans', '?')}")
        print(f"Monitor      : {mon.get('state', '?')}")
        print(f"Last update  : {fmt_ts(mon.get('last_ok_at'))}")
        warnings = d.get("warnings", [])
        for w in warnings:
            print(f"  [{w.get('level', '?')}] {w.get('message', '')}")

    emit(data, args.json, render)


def cmd_service_list(args: argparse.Namespace) -> None:
    params: list[tuple[str, str]] = []
    if args.search:
        params.append(("search", args.search))
    if args.status:
        params.append(("status", args.status))
    if args.category:
        params.append(("category", args.category))
    qs = ("?" + "&".join(f"{k}={v}" for k, v in params)) if params else ""
    data = api(f"/services{qs}")

    def render(d: Any) -> None:
        items = d.get("items", d) if isinstance(d, dict) else d
        if not items:
            print("등록된 서비스가 없습니다.")
            return
        print(f"{'ID':<24} {'상태':<10} {'컨테이너':<10} {'CPU%':>6} {'MEM MB':>8}  이름")
        for s in items:
            c = s.get("containers", {})
            print(
                f"{s['id']:<24} {s.get('status', '?'):<10} "
                f"{str(c.get('running', 0)) + '/' + str(c.get('total', 0)):<10} "
                f"{_num(s.get('cpu_percent')):>6} {_num(s.get('memory_mb')):>8}  {s.get('name', '')}"
            )

    emit(data, args.json, render)


def _num(v: Any) -> str:
    if v is None:
        return "N/A"
    if isinstance(v, float):
        return f"{v:.1f}"
    return str(v)


def cmd_service_show(args: argparse.Namespace) -> None:
    data = api(f"/services/{args.service_id}")

    def render(d: dict[str, Any]) -> None:
        print(f"서비스       : {d.get('name')} ({d.get('id')})")
        print(f"설명         : {d.get('description', '')}")
        print(f"분류         : {d.get('category', '?')}   상태: {d.get('status', '?')}")
        print(f"배포         : {d.get('deployment_type', '?')} @ {d.get('deployment_path', '?')}")
        print(f"Compose      : {d.get('compose_file', '?')}")
        print(f"마지막 배포  : {fmt_ts(d.get('last_deployed_at'))}")
        comps = d.get("components", [])
        if comps:
            print("구성요소:")
            for c in comps:
                req = "필수" if c.get("required") else "선택"
                print(f"  - {c.get('name')} ({c.get('role', '?')}, {req})")
        eps = d.get("endpoints", [])
        if eps:
            print("엔드포인트:")
            for e in eps:
                print(f"  - {e.get('name')}: {e.get('type')} {e.get('exposure')} "
                      f"{e.get('hostname') or ''} -> {e.get('container')}:{e.get('container_port')}")
        warns = d.get("warnings", [])
        for w in warns:
            print(f"  [경고] {w}")

    emit(data, args.json, render)


def cmd_service_validate(args: argparse.Namespace) -> None:
    path = Path(args.path)
    if path.is_dir():
        path = path / "service.yaml"
    if not path.exists():
        raise CliError(f"파일을 찾을 수 없습니다: {path}", EXIT_NOTFOUND)
    doc = _load_yaml(path)
    schema_path = _schema_path()
    if schema_path is None or not schema_path.exists():
        raise CliError("스키마 파일을 찾을 수 없습니다: service.schema.v1.json", EXIT_ERR)
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    try:
        import jsonschema
    except ImportError as exc:  # pragma: no cover
        raise CliError("jsonschema 패키지가 필요합니다: pip install jsonschema", EXIT_ERR) from exc
    validator = jsonschema.Draft7Validator(schema)
    errors = sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path))
    if errors:
        if args.json:
            print(json.dumps({
                "valid": False,
                "errors": [
                    {"path": "/".join(str(p) for p in e.absolute_path) or "(root)",
                     "message": e.message}
                    for e in errors
                ],
            }, ensure_ascii=False, indent=2))
        else:
            print(f"검증 실패: {path}", file=sys.stderr)
            for e in errors:
                loc = "/".join(str(p) for p in e.absolute_path) or "(root)"
                print(f"  - {loc}: {e.message}", file=sys.stderr)
        sys.exit(EXIT_REJECTED)
    result = {"valid": True, "service_id": doc.get("service", {}).get("id")}
    emit(result, args.json,
         lambda d: print(f"검증 통과: {path} (service_id={d['service_id']})"))


def _schema_path() -> Path | None:
    """패키지 내부 스키마를 우선하고, 소스 체크아웃에서는 저장소 루트도 탐색한다."""
    pkg = Path(__file__).resolve().parent / "schemas" / "service.schema.v1.json"
    if pkg.exists():
        return pkg
    repo = Path(__file__).resolve().parent.parent.parent / "schemas" / "service.schema.v1.json"
    return repo if repo.exists() else None


def _load_yaml(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # PyYAML is optional; fall back to a minimal parser message
        return yaml.safe_load(text)
    except ImportError as exc:
        raise CliError(
            "YAML 파싱을 위해 PyYAML이 필요합니다: pip install pyyaml "
            "(또는 uv pip install pyyaml)", EXIT_ERR) from exc


def cmd_port_list(args: argparse.Namespace) -> None:
    data = api("/ports")

    def render(d: Any) -> None:
        items = d.get("items", d) if isinstance(d, dict) else d
        if not items:
            print("등록된 포트 정보가 없습니다.")
            return
        print(f"{'포트':<7} {'프로토콜':<5} {'바인드':<16} {'상태':<12} {'서비스':<22} 비고")
        for p in items:
            print(
                f"{str(p.get('host_port', '-')):<7} {p.get('protocol', 'tcp'):<5} "
                f"{(p.get('bind_addr') or '*'):<16} {p.get('state', '?'):<12} "
                f"{(p.get('service_id') or '-'):<22} {p.get('note', '') or ''}"
            )

    emit(data, args.json, render)


def cmd_port_available(args: argparse.Namespace) -> None:
    params = [f"count={args.count}", f"protocol={args.protocol}"]
    if args.range:
        params.append(f"range={args.range}")
    data = api("/ports/available?" + "&".join(params))

    def render(d: Any) -> None:
        items = d.get("candidates", d.get("items", [])) if isinstance(d, dict) else d
        if not items:
            print("조건에 맞는 가용 포트가 없습니다.")
            return
        print("가용 포트 후보:")
        for p in items:
            print(f"  {p}")

    emit(data, args.json, render)


def cmd_orphan_list(args: argparse.Namespace) -> None:
    data = api("/orphans")

    def render(d: Any) -> None:
        items = d.get("items", d) if isinstance(d, dict) else d
        if not items:
            print("미관리 컨테이너가 없습니다.")
            return
        for o in items:
            print(f"- {o.get('name')} [{o.get('container_id_short', '')}] "
                  f"{o.get('image', '')} ({o.get('state', '?')})")
            print(f"    사유: {o.get('reason', '-')}  추정 서비스: {o.get('guessed_service') or '-'}")
            for port in o.get("ports", []) or []:
                print(f"    포트: {port}")

    emit(data, args.json, render)


def cmd_resource(args: argparse.Namespace) -> None:
    data = api("/resources/host")

    def render(d: dict[str, Any]) -> None:
        cpu = d.get("cpu", {})
        mem = d.get("memory", {})
        disk = d.get("disk", {})
        print(f"CPU    : {_num(cpu.get('percent'))}%  (논리 코어 {cpu.get('cores', '?')})")
        print(f"Memory : {_num(mem.get('used_mb'))} / {_num(mem.get('total_mb'))} MB "
              f"({_num(mem.get('percent'))}%)")
        for fs in disk.get("filesystems", []) or []:
            print(f"Disk   : {fs.get('mount')} {_num(fs.get('used_gb'))}/{_num(fs.get('total_gb'))} GB "
                  f"({_num(fs.get('percent'))}%)")
        sysinfo = d.get("system", {})
        print(f"Host   : {sysinfo.get('hostname', '?')} {sysinfo.get('os', '?')} "
              f"uptime {sysinfo.get('uptime_human', '?')}")
        for w in d.get("warnings", []) or []:
            print(f"  [{w.get('level')}] {w.get('message')}")

    emit(data, args.json, render)


def cmd_logs(args: argparse.Namespace) -> None:
    data = api(f"/services/{args.service_id}/logs?tail={args.tail}")

    def render(d: Any) -> None:
        for line in d.get("lines", []):
            print(line)

    emit(data, args.json, render)


def cmd_deploy_plan(args: argparse.Namespace) -> None:
    path = Path(args.path)
    if not path.exists():
        raise CliError(f"파일을 찾을 수 없습니다: {path}", EXIT_NOTFOUND)
    doc = _load_yaml(path)
    payload: dict[str, Any] = {"service_definition": doc}
    if args.deployment_path:
        payload["deployment_path"] = args.deployment_path
    data = api("/deployments/plan", method="POST", payload=payload)
    emit(data, args.json,
         lambda d: print(json.dumps(d, ensure_ascii=False, indent=2)))


def cmd_deploy_apply(args: argparse.Namespace) -> None:
    if not args.yes:
        raise CliError(
            "배포는 위험 작업입니다. 계획을 확인한 뒤 --yes로 승인하세요.",
            EXIT_USAGE,
        )
    data = api("/deployments", method="POST",
               payload={"service_id": args.service_id, "confirmed": True})
    dep_id = data.get("deployment_id")

    def render(d: dict[str, Any]) -> None:
        print(f"배포 요청됨: {dep_id} (status={d.get('status')})")
        print(f"확인: hub deploy status {dep_id}")

    if not (args.json and args.wait):
        emit(data, args.json, render)
    if not args.wait or not dep_id:
        return

    deadline = time.time() + max(1, args.timeout)
    final: dict[str, Any] | None = None
    while time.time() < deadline:
        final = api(f"/deployments/{dep_id}")
        if final.get("status") in ("succeeded", "failed", "cancelled"):
            break
        time.sleep(2)
    if final is None or final.get("status") not in ("succeeded", "failed", "cancelled"):
        raise CliError(f"배포 상태 확인 시간 초과: {dep_id}", EXIT_ERR)
    if args.json:
        print(json.dumps(final, ensure_ascii=False, indent=2))
    else:
        print(f"배포 결과: {final.get('status')}")
        if final.get("error"):
            print(f"오류: {final['error']}", file=sys.stderr)
    if final.get("status") != "succeeded":
        sys.exit(EXIT_ERR)


def cmd_deploy_status(args: argparse.Namespace) -> None:
    data = api(f"/deployments/{args.deployment_id}")
    emit(data, args.json,
         lambda d: print(f"{d.get('deployment_id')}  {d.get('status')}  "
                         f"service={d.get('service_id')}"))


def cmd_deploy_logs(args: argparse.Namespace) -> None:
    data = api(f"/deployments/{args.deployment_id}/logs")
    emit(data, args.json,
         lambda d: [print(f"{line.get('ts', '-')} {line.get('message', '')}")
                    for line in d.get("lines", [])])


# ---------------------------------------------------------------- auth ----

def cmd_auth_login(args: argparse.Namespace) -> None:
    username = args.username or input("사용자명: ").strip()
    password = getpass.getpass("비밀번호: ")
    url = f"{base_url()}/auth/login"
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, json={"username": username, "password": password})
            if resp.status_code >= 400:
                raise CliError(_detail(resp), EXIT_REJECTED)
            body = resp.json()
            cookies = {c.name: c.value for c in client.cookies.jar}
    except httpx.HTTPError as exc:
        raise CliError(f"Service Hub에 연결할 수 없습니다: {url}\n  원인: {exc}",
                       EXIT_UNREACHABLE) from exc
    csrf = body.get("csrf_token")
    if not csrf:
        raise CliError("로그인 응답에 CSRF 토큰이 없습니다", EXIT_ERR)
    save_session({"base_url": base_url(), "cookies": cookies, "csrf": csrf,
                  "username": username})
    emit({"authenticated": True, "username": username,
          "session_file": str(session_path())}, args.json,
         lambda d: print(f"로그인됨: {d['username']} (세션: {d['session_file']})"))


def cmd_auth_logout(args: argparse.Namespace) -> None:
    try:
        api("/auth/logout", method="POST")
    finally:
        clear_session()
    emit({"authenticated": False}, args.json, lambda d: print("로그아웃되었습니다."))


def cmd_auth_status(args: argparse.Namespace) -> None:
    data = api("/auth/session")
    emit(data, args.json, lambda d: print(
        f"인증됨: {d.get('username')}" if d.get("authenticated")
        else ("초기 관리자 설정이 필요합니다." if d.get("setup_required")
              else "로그인되지 않았습니다. `hub auth login`을 실행하세요.")))


# ---------------------------------------------------------------- parser ----

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        description="N100 Service Hub CLI — 서버 상태 조회 및 표준 배포 인터페이스",
        epilog=(
            "예제:\n"
            "  hub status\n"
            "  hub status --json\n"
            "  hub auth login --username admin\n"
            "  hub service list --category web\n"
            "  hub service show ai-platform --json\n"
            "  hub service validate ./my-service/service.yaml\n"
            "  hub port available --count 5 --range 50000-59999\n"
            "  hub orphan list\n"
            "  hub resource\n"
            "  hub logs ai-platform --tail 100\n"
            "  hub deploy plan /srv/services/sherpa/service.yaml --json\n"
            "  hub deploy apply sherpa --yes --wait\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--url", help=f"Service Hub API 주소 (기본: $HUB_URL 또는 {DEFAULT_BASE})")
    sub = p.add_subparsers(dest="group", required=True)

    sp = sub.add_parser("status", help="서버 및 관리 시스템 전체 상태")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    svc = sub.add_parser("service", help="서비스 관리").add_subparsers(dest="cmd", required=True)
    sl = svc.add_parser("list", help="서비스 목록")
    sl.add_argument("--search")
    sl.add_argument("--status")
    sl.add_argument("--category")
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(func=cmd_service_list)
    ss = svc.add_parser("show", help="서비스 상세")
    ss.add_argument("service_id")
    ss.add_argument("--json", action="store_true")
    ss.set_defaults(func=cmd_service_show)
    sv = svc.add_parser("validate", help="service.yaml 스키마 검증")
    sv.add_argument("path", help="service.yaml 파일 또는 서비스 디렉터리")
    sv.add_argument("--json", action="store_true")
    sv.set_defaults(func=cmd_service_validate)

    prt = sub.add_parser("port", help="포트 관리").add_subparsers(dest="cmd", required=True)
    pl = prt.add_parser("list", help="포트 현황")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(func=cmd_port_list)
    pa = prt.add_parser("available", help="가용 포트 후보")
    pa.add_argument("--count", type=int, default=5)
    pa.add_argument("--range", dest="range", help="예: 50000-59999")
    pa.add_argument("--protocol", default="tcp", choices=["tcp", "udp"])
    pa.add_argument("--json", action="store_true")
    pa.set_defaults(func=cmd_port_available)

    orp = sub.add_parser("orphan", help="미관리 컨테이너").add_subparsers(dest="cmd", required=True)
    ol = orp.add_parser("list", help="미관리 컨테이너 목록")
    ol.add_argument("--json", action="store_true")
    ol.set_defaults(func=cmd_orphan_list)

    res = sub.add_parser("resource", help="서버 자원 상태")
    res.add_argument("--json", action="store_true")
    res.set_defaults(func=cmd_resource)

    lg = sub.add_parser("logs", help="서비스 로그")
    lg.add_argument("service_id")
    lg.add_argument("--tail", type=int, default=200)
    lg.add_argument("--json", action="store_true")
    lg.set_defaults(func=cmd_logs)

    dep = sub.add_parser("deploy", help="표준 배포").add_subparsers(dest="cmd", required=True)
    dp = dep.add_parser("plan", help="배포 계획 생성")
    dp.add_argument("path")
    dp.add_argument("--deployment-path",
                    help="서버의 서비스 디렉터리 (생략 시 HUB_SERVICES_DIR/<service-id>)")
    dp.add_argument("--json", action="store_true")
    dp.set_defaults(func=cmd_deploy_plan)
    da = dep.add_parser("apply", help="배포 실행")
    da.add_argument("service_id")
    da.add_argument("--yes", action="store_true", help="위험 작업 승인 (필수)")
    da.add_argument("--wait", action="store_true", help="완료까지 상태를 폴링")
    da.add_argument("--timeout", type=int, default=300, help="--wait 제한 시간(초)")
    da.add_argument("--json", action="store_true")
    da.set_defaults(func=cmd_deploy_apply)
    dst = dep.add_parser("status", help="배포 작업 상태")
    dst.add_argument("deployment_id")
    dst.add_argument("--json", action="store_true")
    dst.set_defaults(func=cmd_deploy_status)
    dl = dep.add_parser("logs", help="배포 단계 로그")
    dl.add_argument("deployment_id")
    dl.add_argument("--json", action="store_true")
    dl.set_defaults(func=cmd_deploy_logs)

    auth = sub.add_parser("auth", help="세션 인증").add_subparsers(dest="cmd", required=True)
    al = auth.add_parser("login", help="로그인 (세션 저장)")
    al.add_argument("--username")
    al.add_argument("--json", action="store_true")
    al.set_defaults(func=cmd_auth_login)
    ao = auth.add_parser("logout", help="로그아웃 및 세션 삭제")
    ao.add_argument("--json", action="store_true")
    ao.set_defaults(func=cmd_auth_logout)
    ast = auth.add_parser("status", help="세션 상태")
    ast.add_argument("--json", action="store_true")
    ast.set_defaults(func=cmd_auth_status)

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.url:
        os.environ["HUB_URL"] = args.url
    try:
        args.func(args)
    except CliError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        sys.exit(EXIT_ERR)


if __name__ == "__main__":
    main()

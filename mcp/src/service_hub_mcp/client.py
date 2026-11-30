"""Read-only HTTP client for the N100 Service Hub API.

This module performs GET requests only. It never mutates Hub state and never
talks to Docker directly. Callers must still follow AI-OPERATIONS.md: use the
Hub API/CLI for inspection, and get explicit approval before any change.
"""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8420/api/v1"
DEFAULT_PORT_RANGE = "50000-59999"


class HubError(RuntimeError):
    """A Hub API error or connection failure with a user-facing message."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def base_url() -> str:
    return os.environ.get("HUB_URL", DEFAULT_BASE_URL).rstrip("/")


class HubClient:
    """Minimal read-only client. Every public method issues a GET request."""

    def __init__(self, url: str | None = None, timeout: float = 10.0) -> None:
        self._base = (url or base_url()).rstrip("/")
        if not self._base.startswith(("http://", "https://")):
            raise HubError("HUB_URL은 http:// 또는 https:// 로 시작해야 합니다.")
        self._timeout = timeout

    @property
    def base(self) -> str:
        return self._base

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self._base}{path}"
        try:
            resp = httpx.get(url, params=params, timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise HubError(
                f"Service Hub에 연결할 수 없습니다: {url}\n"
                f"  원인: {exc}\n"
                "  확인: N100에서 Hub가 실행 중인지, SSH 터널 또는 HUB_URL이 올바른지 확인하세요."
            ) from exc
        if resp.status_code == 404:
            raise HubError(self._detail(resp), status_code=404)
        if resp.status_code >= 400:
            raise HubError(self._detail(resp), status_code=resp.status_code)
        if not resp.content:
            return None
        return resp.json()

    @staticmethod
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

    # ---- read-only endpoints -------------------------------------------------

    def status(self) -> Any:
        return self.get("/system/status")

    def services(self, search: str | None = None, status: str | None = None,
                 category: str | None = None) -> Any:
        params: dict[str, str] = {}
        if search:
            params["search"] = search
        if status:
            params["status"] = status
        if category:
            params["category"] = category
        return self.get("/services", params or None)

    def service(self, service_id: str) -> Any:
        return self.get(f"/services/{quote(service_id, safe='')}")

    def ports(self) -> Any:
        return self.get("/ports")

    def available_ports(self, count: int = 5, port_range: str = DEFAULT_PORT_RANGE,
                        protocol: str = "tcp") -> Any:
        if not 1 <= count <= 50:
            raise HubError("count는 1~50 사이여야 합니다.")
        if protocol not in ("tcp", "udp"):
            raise HubError("protocol은 tcp 또는 udp만 가능합니다.")
        if "-" not in port_range:
            raise HubError("port_range는 예: 50000-59999 형식이어야 합니다.")
        return self.get("/ports/available", {
            "count": count, "range": port_range, "protocol": protocol,
        })

    def orphans(self) -> Any:
        return self.get("/orphans")

    def host_resources(self) -> Any:
        return self.get("/resources/host")

    def logs(self, service_id: str, tail: int = 200) -> Any:
        if not 1 <= tail <= 1000:
            raise HubError("tail은 1~1000 사이여야 합니다.")
        return self.get(f"/services/{quote(service_id, safe='')}/logs", {"tail": tail})

"""Read-only MCP server for N100 Service Hub.

Exposes inspection tools only. It never reserves ports, changes services, or
touches Docker. Mutating operations must go through the approved Hub UI/API
with the documented approval flow.
"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from .client import DEFAULT_PORT_RANGE, HubClient, HubError

INSTRUCTIONS = (
    "N100 Service Hub의 읽기 전용 도구입니다. "
    "Docker를 직접 조작하지 말고, 변경/배포는 Hub API/CLI 또는 승인된 웹 UI로만 수행하세요. "
    "이 서버는 상태 조회만 제공하며 포트 예약·서비스 수정·배포를 수행하지 않습니다."
)

mcp = MCPServer("service-hub", instructions=INSTRUCTIONS)


def _client() -> HubClient:
    return HubClient()


def _call(fn, *args: Any, **kwargs: Any) -> Any:
    """Run a read and surface Hub errors as data the agent can act on."""
    try:
        return fn(*args, **kwargs)
    except HubError as exc:
        return {
            "error": str(exc),
            "code": exc.code,
            "status_code": exc.status_code,
            "hint": "Hub 실행 여부와 HUB_URL(기본 http://127.0.0.1:8420/api/v1)을 확인하세요.",
        }


@mcp.tool()
def hub_status() -> dict[str, Any]:
    """Hub, Docker, monitor, and server status."""
    return _call(_client().status)


@mcp.tool()
def list_services(search: str | None = None, status: str | None = None,
                  category: str | None = None) -> dict[str, Any]:
    """List registered services. Optional search/status/category filters."""
    return _call(_client().services, search=search, status=status, category=category)


@mcp.tool()
def get_service(service_id: str) -> dict[str, Any]:
    """Show one registered service with components and endpoints."""
    return _call(_client().service, service_id)


@mcp.tool()
def list_ports() -> dict[str, Any]:
    """List the port registry (reserved, bound, conflict, orphan)."""
    return _call(_client().ports)


@mcp.tool()
def find_available_ports(count: int = 5, port_range: str = DEFAULT_PORT_RANGE,
                         protocol: str = "tcp") -> dict[str, Any]:
    """Find free host-port candidates. Defaults to the 50000-59999 policy range."""
    return _call(_client().available_ports, count=count, port_range=port_range,
                 protocol=protocol)


@mcp.tool()
def list_orphans() -> dict[str, Any]:
    """List unmanaged containers detected by the Hub (read-only)."""
    return _call(_client().orphans)


@mcp.tool()
def get_resources() -> dict[str, Any]:
    """Host CPU, memory, disk, and warning status."""
    return _call(_client().host_resources)


@mcp.tool()
def get_logs(service_id: str, tail: int = 200) -> dict[str, Any]:
    """Recent logs for a registered service (1-1000 lines)."""
    return _call(_client().logs, service_id, tail=tail)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

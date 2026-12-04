from __future__ import annotations

import http.client
import os
from typing import cast

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .mcp_tools import create_mcp_server, invoke_tool
from .sync_control import connection_status
from .sync_control import request as sync_request
from .unix_http import UnixHTTPConnection

server = create_mcp_server(
    allow_records=True,
    sync_trigger_socket=os.environ.get("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET"),
)


async def call_tool(request: Request) -> JSONResponse:
    raw = cast(object, await request.json())
    if not isinstance(raw, dict):
        return JSONResponse({"error": "invalid request"}, status_code=400)
    payload = cast(dict[str, object], raw)
    if set(payload) != {"name", "arguments"}:
        return JSONResponse({"error": "invalid request"}, status_code=400)
    if not isinstance(payload["name"], str) or not isinstance(payload["arguments"], dict):
        return JSONResponse({"error": "invalid request"}, status_code=400)
    arguments = cast(dict[str, object], payload["arguments"])
    result = await run_in_threadpool(invoke_tool, server, payload["name"], arguments)
    return JSONResponse(result)


def _probe(
    connection: http.client.HTTPConnection,
    method: str,
    path: str,
    expected: int,
) -> bool:
    try:
        connection.request(
            method,
            path,
            body="{}" if method == "POST" else None,
            headers={"Host": "samsung-health"},
        )
        return connection.getresponse().status == expected
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _health_reason() -> str | None:
    cli = UnixHTTPConnection(
        os.environ.get("SAMSUNG_HEALTH_CLI_SOCKET", "/run/shmcp/admin/cli.sock"), timeout=2
    )
    if not _probe(cli, "POST", "/cli", 400):
        return "cli_unavailable"
    frontend = http.client.HTTPConnection("127.0.0.1", 80, timeout=2)
    if not _probe(frontend, "GET", "/mcp", 406):
        return "mcp_unavailable"
    worker_socket = os.environ.get("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET")
    if not worker_socket:
        return "worker_unavailable"
    try:
        status = sync_request(worker_socket, "GET", "/sync/status")
    except (OSError, ValueError):
        return "worker_unavailable"
    connection = connection_status(status, configured=True)
    if connection["persistent_failure"]:
        return cast(str, connection["connection_failure_reason"])
    return None


async def healthz(_request: Request) -> JSONResponse:
    reason = await run_in_threadpool(_health_reason)
    return (
        JSONResponse({"status": "unhealthy", "reason": reason}, status_code=503)
        if reason
        else JSONResponse({"status": "healthy"})
    )


app = Starlette(
    routes=[
        Route("/tool", call_tool, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
    ]
)

if __name__ == "__main__":
    uvicorn.run(app, uds="/run/shmcp/mcp/mcp.sock")

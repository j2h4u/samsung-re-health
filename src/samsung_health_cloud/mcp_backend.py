from __future__ import annotations

import os
from typing import cast

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .mcp_tools import create_mcp_server, invoke_tool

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


app = Starlette(routes=[Route("/tool", call_tool, methods=["POST"])])

if __name__ == "__main__":
    uvicorn.run(app, uds="/run/shmcp/mcp/mcp.sock")

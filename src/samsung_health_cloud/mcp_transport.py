from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from importlib.metadata import version
from typing import TYPE_CHECKING, cast

from . import ops_journal
from .exceptions import SamsungHealthError
from .mcp_context import bound_call
from .mcp_tools import create_mcp_server, invoke_tool, list_registered_tools

if TYPE_CHECKING:
    from mcp.server import ServerRequestContext
    from mcp.types import CallToolRequestParams, PaginatedRequestParams
    from starlette.applications import Starlette
    from starlette.types import Receive, Scope, Send

    from .mcp_tools import SamsungHealthMcpServer


INSTRUCTIONS = (
    "The user's own Samsung Health data, copied from Samsung Cloud to a local store: sleep, steps, "
    "heart rate, exercise, weight and more. Start with summary for a day, analyze for sleep, activity "
    "or exercise over a period, and inventory to find any other metric, then query to read it with "
    "SQL. Answers come from the local copy: check sync_status before judging recent days, and use "
    "refresh=true there to update it. Nothing here changes the Samsung account."
)


def _call_remote_tool(
    backend_socket: str,
    _server: SamsungHealthMcpServer,
    name: str,
    arguments: dict[str, object],
) -> dict[str, object]:
    import httpx

    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=backend_socket),
            timeout=httpx.Timeout(600, connect=3),
        ) as client:
            response = client.post(
                "http://localhost/tool", json={"name": name, "arguments": arguments}
            )
            response.raise_for_status()
            return cast(dict[str, object], response.json())
    except (httpx.HTTPError, ValueError):
        from .serialization import error_envelope

        return error_envelope("internal_error", "An internal error occurred during tool execution.")


def _argument_error(
    server: SamsungHealthMcpServer, name: str, arguments: dict[str, object]
) -> str | None:
    import jsonschema

    for tool in list_registered_tools(server):
        if tool["name"] == name:
            try:
                jsonschema.validate(arguments, cast(dict[str, object], tool["inputSchema"]))
            except jsonschema.ValidationError as exc:
                return exc.message
    return None


def build_sdk_server(mcp_server: SamsungHealthMcpServer):
    try:
        from anyio import CancelScope, CapacityLimiter, to_thread
        from mcp.server import Server
        from mcp.types import (
            CallToolResult,
            ListToolsResult,
            TextContent,
            Tool,
            ToolAnnotations,
        )
    except ImportError as exc:
        raise SamsungHealthError("MCP support requires installation with the 'mcp' extra") from exc

    backend_socket = os.environ.get("SAMSUNG_HEALTH_MCP_SOCKET")

    sync_limiter = CapacityLimiter(1)
    query_limiter = CapacityLimiter(1)
    tool_invoker = partial(_call_remote_tool, backend_socket) if backend_socket else invoke_tool

    async def handle_list_tools(
        _ctx: ServerRequestContext, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=tool["name"],
                    description=tool["description"],
                    input_schema=cast(dict[str, object], tool["inputSchema"]),
                    annotations=ToolAnnotations.model_validate(tool["annotations"]),
                )
                for tool in list_registered_tools(mcp_server)
            ]
        )

    async def call_tool(name: str, arguments: dict[str, object]) -> CallToolResult:
        problem = _argument_error(mcp_server, name, arguments)
        if problem is not None:
            return CallToolResult(
                content=[TextContent(type="text", text=f"Input validation error: {problem}")],
                is_error=True,
            )
        result = await to_thread.run_sync(
            tool_invoker,
            mcp_server,
            name,
            arguments,
            limiter=query_limiter
            if name == "query"
            else sync_limiter
            if name == "sync" or (name == "sync_status" and arguments.get("refresh") is True)
            else None,
        )
        payload = result.get("data") if result["ok"] else result["error"]
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, sort_keys=True))],
            structured_content=cast(dict[str, object], payload)
            if isinstance(payload, dict)
            else None,
            is_error=not result["ok"],
        )

    async def handle_call_tool(
        _ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        name = params.name
        arguments = cast(dict[str, object], params.arguments or {})
        if not mcp_server.tools.has_tool(name) or not ops_journal.configured():
            return await call_tool(name, arguments)
        run_id = ops_journal.new_run_id()
        with bound_call(run_id) as stats:
            start = time.monotonic()
            outcome = "cancelled"
            fields: dict[str, str] = {"tool": name}
            group_by = arguments.get("group_by")
            if (
                name == "analyze"
                and isinstance(group_by, str)
                and group_by in {"day", "week", "month", "year"}
            ):
                fields["group_by"] = group_by
            try:
                result = await call_tool(name, arguments)
                outcome = "error" if result.is_error else "ok"
                return result
            except Exception:
                outcome = "error"
                raise
            finally:
                with CancelScope(shield=True):
                    await to_thread.run_sync(
                        partial(
                            ops_journal.emit,
                            "mcp",
                            "tool_call",
                            run_id=run_id,
                            outcome=outcome,
                            duration_ms=int((time.monotonic() - start) * 1000),
                            **fields,
                            **stats,
                        )
                    )

    return Server(
        "samsung-re-health",
        version=version("samsung-re-health"),
        instructions=INSTRUCTIONS,
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
    )


def run_stdio_server(server: SamsungHealthMcpServer | None = None) -> int:
    """Run the pinned official MCP SDK server over stdio."""
    official = build_sdk_server(server or create_mcp_server())
    import anyio
    from mcp.server.stdio import stdio_server

    async def serve() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await official.run(
                read_stream,
                write_stream,
                official.create_initialization_options(),
            )

    anyio.run(serve)

    return 0


def run_http_server(
    server: SamsungHealthMcpServer, host: str, port: int, allowed_hosts: list[str]
) -> int:
    official = build_sdk_server(server)
    import uvicorn
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.routing import Route

    manager = StreamableHTTPSessionManager(
        official,
        stateless=True,
        json_response=True,
        security_settings=TransportSecuritySettings(allowed_hosts=allowed_hosts),
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            yield

    class McpEndpoint:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/mcp", McpEndpoint())], lifespan=lifespan)
    uvicorn.run(app, host=host, port=port)
    return 0

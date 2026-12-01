from __future__ import annotations

import argparse
import json
import os
import re
import socket
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Any

from . import ops_journal
from .client import SamsungHealthClient, SamsungHealthLocalClient
from .config import HealthConfig
from .exceptions import SamsungHealthError, UsageError
from .metric_discovery import discover, field_selection_policy, load_registry, measurement_forms
from .serialization import envelope, error_envelope, project_numeric_fields, redact_raw_records
from .state import StateStore

__all__ = [
    "SamsungHealthMcpServer",
    "create_mcp_server",
    "invoke_tool",
    "list_registered_tools",
    "main",
    "run_stdio_server",
]

MAX_RECORD_LIMIT = 50
_MANIFEST_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")
_call_run_id: ContextVar[str | None] = ContextVar("mcp_call_run_id", default=None)
_call_stats: ContextVar[dict[str, int] | None] = ContextVar("mcp_call_stats", default=None)


class SamsungHealthMcpServer:
    """Stdio-based Model Context Protocol (MCP) server for Samsung Health Cloud."""

    def __init__(
        self,
        config: HealthConfig | None = None,
        *,
        allow_records: bool = False,
        allow_sync: bool = False,
        sync_trigger_socket: str | Path | None = None,
    ) -> None:
        self.config = config or HealthConfig()
        self.allow_records = allow_records
        self.allow_sync = allow_sync
        self.sync_trigger_socket = sync_trigger_socket
        self._tools: dict[str, dict[str, Any]] = {}
        self._register_default_tools()

    def _register_tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[..., Any],
        *,
        read_only: bool = True,
        destructive: bool = False,
        idempotent: bool = True,
        open_world: bool = False,
    ) -> None:
        self._tools[name] = {
            "name": name,
            "description": description,
            "inputSchema": input_schema,
            "annotations": {
                "readOnlyHint": read_only,
                "destructiveHint": destructive,
                "idempotentHint": idempotent,
                "openWorldHint": open_world,
            },
            "handler": handler,
        }

    def _register_default_tools(self) -> None:
        # 1. status (strictly offline local inspection)
        self._register_tool(
            name="status",
            description="Inspect local authentication token presence and expiration timestamps without exposing secrets.",
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            handler=self._tool_status,
        )

        # 2. types
        self._register_tool(
            name="types",
            description="List supported Samsung Health manifest types and schema revision metadata.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional type name, alias, or substring filter",
                    }
                },
                "additionalProperties": False,
            },
            handler=self._tool_types,
        )

        # 3. inventory
        self._register_tool(
            name="inventory",
            description="Discover Samsung Health metric groups and searchable fields. Inspect definitions, local data availability, and record coverage.",
            input_schema={
                "type": "object",
                "properties": {
                    "manifest_id": {
                        "type": "string",
                        "description": "Optional manifest ID or alias to inspect",
                    },
                    "group": {
                        "type": "string",
                        "description": "List catalog types in a metric group",
                    },
                    "query": {
                        "type": "string",
                        "description": "Search schema field names and descriptions",
                    },
                    "field": {
                        "type": "string",
                        "description": "Exact field path; requires full manifest_id",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=self._tool_inventory,
        )

        # 4. analyze
        self._register_tool(
            name="analyze",
            description="Run structured analytics for sleep, daily activity, exercise, or generic types with formula provenance.",
            input_schema={
                "type": "object",
                "required": ["health_type"],
                "properties": {
                    "health_type": {
                        "type": "string",
                        "description": "Metric to analyze (e.g. sleep, activity, exercise, weight)",
                    },
                    "group_by": {
                        "type": "string",
                        "enum": ["day", "week", "month", "year"],
                        "description": "Calendar bucket size; requires field, since and until",
                    },
                    "field": {
                        "type": "string",
                        "description": "Measurement or categorical field listed by inventory",
                    },
                    "period": {
                        "type": "string",
                        "enum": ["day", "week", "month"],
                        "description": "Temporal aggregation period",
                    },
                    "latest": {
                        "type": "boolean",
                        "description": "Analyze the single latest relevant source record",
                    },
                    "since": {
                        "type": "string",
                        "description": "Start ISO-8601 timestamp or date",
                    },
                    "until": {
                        "type": "string",
                        "description": "End ISO-8601 timestamp or date",
                    },
                    "all_history": {
                        "type": "boolean",
                        "description": "Analyze entire historical local dataset",
                    },
                    "compare": {
                        "type": "string",
                        "enum": ["previous"],
                        "description": "Compare against preceding equivalent period",
                    },
                },
                "additionalProperties": False,
            },
            handler=self._tool_analyze,
        )

        # 5. summary
        self._register_tool(
            name="summary",
            description="Generate a unified multi-metric daily summary across steps, sleep, heart rate, and weight.",
            input_schema={
                "type": "object",
                "properties": {
                    "day": {
                        "type": "string",
                        "description": "Target date in YYYY-MM-DD format (defaults to current date)",
                    }
                },
                "additionalProperties": False,
            },
            handler=self._tool_summary,
        )

        # 6. sync_status
        self._register_tool(
            name="sync_status",
            description="Inspect cache status and per-stream timestamps of the latest successful sync. Set refresh=true to request a background refresh; acceptance does not mean it has completed.",
            input_schema={
                "type": "object",
                "properties": {"refresh": {"type": "boolean", "default": False}},
                "additionalProperties": False,
            },
            handler=self._tool_sync_status,
            read_only=not bool(self.sync_trigger_socket),
            idempotent=not bool(self.sync_trigger_socket),
            open_world=bool(self.sync_trigger_socket),
        )

        # 7. read_records (sensitive / bounded / opt-in)
        if self.allow_records:
            self._register_tool(
                name="query",
                description="Query approved local health tables with read-only SQL. Find tables and columns with inventory(manifest_id).",
                input_schema={
                    "type": "object",
                    "required": ["sql", "tables", "since", "until"],
                    "properties": {
                        "sql": {"type": "string", "minLength": 1, "maxLength": 4096},
                        "tables": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 4,
                            "uniqueItems": True,
                        },
                        "since": {
                            "type": "string",
                            "description": "Start ISO-8601 date or timestamp",
                        },
                        "until": {
                            "type": "string",
                            "description": "End ISO-8601 date or timestamp; dates include the whole local day",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_query,
            )
            self._register_tool(
                name="read_records",
                description="Retrieve bounded, privacy-redacted cached records; HRV intervals are decoded or null if invalid or oversized.",
                input_schema={
                    "type": "object",
                    "required": ["manifest_id"],
                    "properties": {
                        "manifest_id": {
                            "type": "string",
                            "description": "Target manifest ID or human alias",
                        },
                        "since": {
                            "type": "string",
                            "description": "Start ISO-8601 timestamp filter",
                        },
                        "until": {
                            "type": "string",
                            "description": "End ISO-8601 timestamp filter",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_RECORD_LIMIT,
                            "description": f"Maximum records to retrieve (clamped to {MAX_RECORD_LIMIT})",
                        },
                        "field": {
                            "type": "string",
                            "description": "Select one approved numeric measurement",
                        },
                        "fields": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 50,
                            "uniqueItems": True,
                            "description": "Select approved numeric measurements",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "Pagination offset",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_read_records,
            )

        # 8. sync (opt-in)
        if self.allow_sync:
            self._register_tool(
                name="sync",
                description="Synchronize health records from Samsung Cloud into the local mirror database.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "manifest_id": {
                            "type": "string",
                            "description": "Specific manifest to synchronize (or omitted for core types)",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "Force sync ignoring cache freshness",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_sync,
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=True,
            )

    # Tool implementations
    def _tool_status(self, **_kwargs: Any) -> Any:
        store = StateStore(self.config.state_path)
        state = store.load()
        return {
            "health_access_token_present": bool(state.health_access_token),
            "health_access_expires_at": state.health_access_expires_at,
            "health_refresh_token_present": bool(state.health_refresh_token),
            "health_refresh_expires_at": state.health_refresh_expires_at,
            "cloud_token_present": bool(state.cloud_token),
            "cloud_expires_at": state.cloud_expires_at,
            "registration_present": bool(state.registration_id),
            "user_id_present": bool(state.user_id),
            "cdid_present": bool(state.cdid),
            "master_state_present": self.config.master_state_path.exists(),
        }

    def _tool_types(self, query: str | None = None, **_kwargs: Any) -> Any:
        if query and (len(query) > 100 or not _MANIFEST_ID_PATTERN.fullmatch(query)):
            raise UsageError("invalid manifest query parameter")
        with SamsungHealthLocalClient(config=self.config) as client:
            return client.types(query=query)

    def _tool_inventory(
        self,
        manifest_id: str | None = None,
        group: str | None = None,
        query: str | None = None,
        field: str | None = None,
        limit: int = 50,
        offset: int = 0,
        **_kwargs: Any,
    ) -> Any:
        if manifest_id and (
            len(manifest_id) > 100 or not _MANIFEST_ID_PATTERN.fullmatch(manifest_id)
        ):
            raise UsageError("invalid manifest ID parameter")
        with (
            SamsungHealthLocalClient(config=self.config) as client,
            client.cache.publication_lock(),
        ):
            if any(value is not None for value in (group, query, field)):
                return discover(
                    client.cache,
                    self.config.cache_path,
                    self.allow_records,
                    group=group,
                    query=query,
                    manifest_id=manifest_id,
                    field=field,
                    limit=limit,
                    offset=offset,
                )
            result = client.inventory(manifest_id=manifest_id)
            if manifest_id:
                result["measurement_forms"] = measurement_forms(
                    result["manifest_id"],
                    self.allow_records,
                    load_registry(self.config.cache_path)[0],
                )
                if self.allow_records:
                    from .sql_datasets import sql_datasets

                    result["sql_tables"] = [
                        dataset.describe()
                        for dataset in sql_datasets(
                            client.cache, self.config.cache_path, manifest_id=result["manifest_id"]
                        ).values()
                    ]
            else:
                result["discovery"] = discover(
                    client.cache, self.config.cache_path, self.allow_records
                )
            return result

    def _tool_query(self, sql: str, tables: list[str], since: str, until: str) -> Any:
        from .sql_worker import run_query_worker

        return run_query_worker(self.config, sql=sql, tables=tables, since=since, until=until)

    def _tool_analyze(
        self,
        health_type: str,
        period: str | None = None,
        latest: bool = False,
        since: str | None = None,
        until: str | None = None,
        all_history: bool = False,
        compare: str | None = None,
        group_by: str | None = None,
        field: str | None = None,
        **_kwargs: Any,
    ) -> Any:
        if (
            not health_type
            or len(health_type) > 100
            or not _MANIFEST_ID_PATTERN.fullmatch(health_type)
        ):
            raise UsageError("invalid health_type parameter")
        if (group_by is not None or field is not None) and not self.allow_records:
            raise UsageError("grouped analysis requires --allow-records")
        with SamsungHealthLocalClient(config=self.config) as client:
            return client.analyze(
                health_type=health_type,
                period=period,
                latest=latest,
                since=since,
                until=until,
                all_history=all_history,
                compare=compare,
                group_by=group_by,
                field=field,
                **({"_stats": _call_stats.get()} if _call_stats.get() is not None else {}),
            )

    def _tool_summary(self, day: str | None = None, **_kwargs: Any) -> Any:
        if day and len(day) > 30:
            raise UsageError("invalid date parameter length")
        with SamsungHealthLocalClient(config=self.config) as client:
            return client.summary(day=day)

    def _tool_sync_status(self, refresh: bool = False, **_kwargs: Any) -> Any:
        if refresh:
            run_id = _call_run_id.get()
            ops_journal.emit("mcp", "refresh_requested", run_id=run_id, outcome="accepted")
            try:
                if not self.sync_trigger_socket:
                    raise UsageError("Background refresh is not configured.")
                self._request_refresh()
            except BaseException:
                ops_journal.emit("mcp", "refresh_queued", run_id=run_id, outcome="rejected")
                raise
            ops_journal.emit("mcp", "refresh_queued", run_id=run_id, outcome="accepted")
        with SamsungHealthLocalClient(config=self.config) as client:
            return {
                **client.cache_status(),
                "sync_in_progress": client.cache.sync_in_progress(),
                "refresh_accepted": refresh,
            }

    def _request_refresh(self) -> None:
        deadline = time.monotonic() + 2.0
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(2.0)
                connection.connect(str(self.sync_trigger_socket))
                response = b""
                while len(response) <= len(b"accepted\n"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    connection.settimeout(remaining)
                    chunk = connection.recv(len(b"accepted\n") + 1 - len(response))
                    if not chunk:
                        break
                    response += chunk
        except OSError as exc:
            raise SamsungHealthError(
                "Refresh request failed; check that the local refresh service is running and accessible."
            ) from exc
        if response != b"accepted\n":
            raise SamsungHealthError(
                "Refresh service returned an unexpected response; check the local refresh service."
            )

    def _tool_read_records(
        self,
        manifest_id: str,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        offset: int = 0,
        field: str | None = None,
        fields: list[str] | None = None,
        **_kwargs: Any,
    ) -> Any:
        if (
            not manifest_id
            or len(manifest_id) > 100
            or not _MANIFEST_ID_PATTERN.fullmatch(manifest_id)
        ):
            raise UsageError("invalid manifest_id parameter")
        clamped_limit = limit
        clamped_offset = offset
        with (
            SamsungHealthLocalClient(config=self.config) as client,
            client.cache.publication_lock(),
        ):
            types = client.types(manifest_id)
            if field is not None and fields is not None:
                raise UsageError("choose field or fields, not both")
            selected = [field] if field is not None else fields
            if selected is not None:
                if (
                    not isinstance(selected, list)
                    or not 1 <= len(selected) <= 50
                    or any(not isinstance(item, str) for item in selected)
                    or len(set(selected)) != len(selected)
                ):
                    raise UsageError("fields must contain 1 to 50 distinct field names")
                schemas, _ = load_registry(self.config.cache_path)
                if len(types) != 1:
                    raise UsageError("field selection is not approved for this manifest and field")
                resolved = types[0]["manifest_id"]
                policies = {
                    item: field_selection_policy(resolved, item, schemas) for item in selected
                }
                if "invalid" in policies.values():
                    raise UsageError("field selection is not approved for this manifest and field")
                observed = client.cache.numeric_fields(
                    resolved, [item for item, policy in policies.items() if policy == "observed"]
                )
                if any(
                    policy == "observed" and item not in observed
                    for item, policy in policies.items()
                ):
                    raise UsageError("field selection is not approved for this manifest and field")
            records = client.read_data(
                manifest_id=manifest_id,
                since=since,
                until=until,
                limit=clamped_limit,
                offset=clamped_offset,
                envelope=False,
            )
            is_hrv = len(types) == 1 and types[0]["manifest_id"] == "com.samsung.health.hrv"
            clean_records = (
                [
                    project_numeric_fields(record, selected, manifest_id=resolved)
                    for record in records
                ]
                if selected is not None
                else redact_raw_records(records, hrv=is_hrv)
            )
            return {
                "manifest_id": manifest_id,
                "count": len(clean_records),
                "offset": clamped_offset,
                "limit": clamped_limit,
                "next_offset": clamped_offset + len(clean_records)
                if len(clean_records) == clamped_limit
                else None,
                "records": clean_records,
            }

    def _tool_sync(
        self,
        manifest_id: str | None = None,
        force: bool = False,
        **_kwargs: Any,
    ) -> Any:
        if manifest_id and (
            len(manifest_id) > 100 or not _MANIFEST_ID_PATTERN.fullmatch(manifest_id)
        ):
            raise UsageError("invalid manifest_id parameter")
        with SamsungHealthClient(config=self.config) as client:
            return client.sync(
                manifest_id=manifest_id,
                force=force,
            )


def create_mcp_server(
    config: HealthConfig | None = None,
    *,
    allow_records: bool = False,
    allow_sync: bool = False,
    sync_trigger_socket: str | Path | None = None,
) -> SamsungHealthMcpServer:
    return SamsungHealthMcpServer(
        config=config,
        allow_records=allow_records,
        allow_sync=allow_sync,
        sync_trigger_socket=sync_trigger_socket,
    )


def list_registered_tools(server: SamsungHealthMcpServer) -> list[dict[str, Any]]:
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": tool["inputSchema"],
            "annotations": tool["annotations"],
        }
        for tool in server._tools.values()
    ]


def invoke_tool(
    server: SamsungHealthMcpServer, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    if _call_run_id.get() is not None or name not in server._tools or not ops_journal.configured():
        return _invoke_tool(server, name, arguments)
    run_id = ops_journal.new_run_id()
    token = _call_run_id.set(run_id)
    stats: dict[str, int] = {}
    stats_token = _call_stats.set(stats)
    start = time.monotonic()
    outcome = "cancelled"
    try:
        result = _invoke_tool(server, name, arguments)
        outcome = "ok" if result["ok"] else "error"
        return result
    finally:
        ops_journal.emit(
            "mcp",
            "tool_call",
            run_id=run_id,
            outcome=outcome,
            duration_ms=int((time.monotonic() - start) * 1000),
            tool=name,
            **stats,
        )
        _call_stats.reset(stats_token)
        _call_run_id.reset(token)


def _invoke_tool(
    server: SamsungHealthMcpServer, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    if name not in server._tools:
        return error_envelope("tool_not_found", f"unknown or disabled MCP tool: {name}")

    tool_def = server._tools[name]
    validation_error = _validate_arguments(tool_def.get("inputSchema", {}), arguments)
    if validation_error:
        return error_envelope("invalid_arguments", validation_error)

    handler = tool_def["handler"]
    try:
        data = handler(**arguments)
        return envelope(data)
    except UsageError as exc:
        return error_envelope("invalid_arguments", str(exc))
    except SamsungHealthError as exc:
        return error_envelope("health_error", str(exc))
    except Exception:  # noqa: BLE001
        return error_envelope("internal_error", "An internal error occurred during tool execution.")


def _validate_arguments(schema: dict[str, Any], arguments: Any) -> str | None:
    """Validate the exact JSON subset used by MCP schemas without Python coercion."""
    if not isinstance(arguments, dict):
        return "arguments must be a JSON object"
    properties = schema.get("properties", {})
    unknown = set(arguments) - set(properties)
    if unknown:
        return f"unknown argument(s): {', '.join(sorted(unknown))}"
    missing = set(schema.get("required", [])) - set(arguments)
    if missing:
        return f"missing required argument(s): {', '.join(sorted(missing))}"
    json_types = {
        "string": lambda value: isinstance(value, str),
        "boolean": lambda value: isinstance(value, bool),
        "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
        "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
        "object": lambda value: isinstance(value, dict),
        "array": lambda value: isinstance(value, list),
    }
    for key, value in arguments.items():
        spec = properties[key]
        expected = spec.get("type")
        check = json_types.get(expected)
        if check is not None and not check(value):
            return f"argument {key} must have JSON type {expected}"
        if "enum" in spec and value not in spec["enum"]:
            return f"argument {key} is not an allowed value"
        if "minimum" in spec and value < spec["minimum"]:
            return f"argument {key} is below its minimum"
        if "maximum" in spec and value > spec["maximum"]:
            return f"argument {key} exceeds its maximum"
    return None


def _build_sdk_server(mcp_server: SamsungHealthMcpServer):
    try:
        from anyio import CancelScope, CapacityLimiter, to_thread
        from mcp.server.lowlevel import Server
        from mcp.types import CallToolRequest, CallToolResult, TextContent, Tool, ToolAnnotations
    except ImportError as exc:
        raise SamsungHealthError("MCP support requires installation with the 'mcp' extra") from exc

    official = Server("samsung-re-health", version="0.7.2")
    sync_limiter = CapacityLimiter(1)
    query_limiter = CapacityLimiter(1)

    @official.list_tools()
    async def handle_list_tools() -> list[Tool]:
        return [
            Tool(
                name=tool["name"],
                description=tool["description"],
                inputSchema=tool["inputSchema"],
                annotations=ToolAnnotations(**tool["annotations"]),
            )
            for tool in list_registered_tools(mcp_server)
        ]

    @official.call_tool(validate_input=True)
    async def handle_call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
        result = await to_thread.run_sync(
            invoke_tool,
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
            structuredContent=payload if isinstance(payload, dict) else None,
            isError=not result["ok"],
        )

    sdk_handler = official.request_handlers[CallToolRequest]

    async def logged_call(req):
        name = req.params.name
        if name not in mcp_server._tools or not ops_journal.configured():
            return await sdk_handler(req)
        run_id = ops_journal.new_run_id()
        token = _call_run_id.set(run_id)
        stats: dict[str, int] = {}
        stats_token = _call_stats.set(stats)
        start = time.monotonic()
        outcome = "cancelled"
        fields = {"tool": name}
        arguments = req.params.arguments or {}
        group_by = arguments.get("group_by")
        if (
            name == "analyze"
            and isinstance(group_by, str)
            and group_by in {"day", "week", "month", "year"}
        ):
            fields["group_by"] = group_by
        try:
            result = await sdk_handler(req)
            outcome = "error" if result.root.isError else "ok"
            return result
        except Exception:
            outcome = "error"
            raise
        finally:
            try:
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
            finally:
                _call_stats.reset(stats_token)
                _call_run_id.reset(token)

    official.request_handlers[CallToolRequest] = logged_call
    return official


def run_stdio_server(server: SamsungHealthMcpServer | None = None) -> int:
    """Run the pinned official MCP SDK server over stdio."""
    official = _build_sdk_server(server or create_mcp_server())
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


def _run_http_server(
    server: SamsungHealthMcpServer, host: str, port: int, allowed_hosts: list[str]
) -> int:
    official = _build_sdk_server(server)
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
    async def lifespan(_app):
        async with manager.run():
            yield

    class McpEndpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/mcp", McpEndpoint())], lifespan=lifespan)
    uvicorn.run(app, host=host, port=port)
    return 0


def main(argv: list[str] | None = None) -> int:
    import sys

    prog_name = os.path.basename(sys.argv[0]) if sys.argv else "samsung-re-health-mcp"
    if "samsung-health-mcp" in prog_name and "samsung-re-health-mcp" not in prog_name:
        print(
            "Warning: 'samsung-health-mcp' MCP command is deprecated; please use 'samsung-re-health-mcp'.",
            file=sys.stderr,
        )

    parser = argparse.ArgumentParser(
        prog="samsung-re-health-mcp",
        description="Unofficial reverse-engineered Samsung Health SDK, JSON CLI & MCP server",
    )
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", help="HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP bind port (default: 8000)")
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="Additional HTTP Host header value (include non-default port; repeatable)",
    )
    parser.add_argument(
        "--timezone",
        default=None,
        help="Timezone for dates and bounds (default: UTC or environment)",
    )
    parser.add_argument(
        "--master-state", type=Path, default=None, help="Override path to master credentials"
    )
    parser.add_argument("--state", type=Path, default=None, help="Override path to session state")
    parser.add_argument(
        "--cache",
        "--cache-db",
        dest="cache",
        type=Path,
        default=None,
        help="Override path to SQLite cache",
    )
    parser.add_argument(
        "--allow-records", action="store_true", help="Opt-in to enable raw record retrieval tool"
    )
    parser.add_argument(
        "--allow-sync", action="store_true", help="Opt-in to enable cloud synchronization tool"
    )
    parser.add_argument(
        "--sync-trigger-socket",
        default=os.environ.get("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET"),
        help="Opt-in to enable background refresh through a local Unix socket",
    )

    args = parser.parse_args(argv)
    if args.transport == "stdio" and (
        args.host is not None or args.port is not None or args.allowed_host
    ):
        parser.error("HTTP options require --transport streamable-http")
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.host in {"0.0.0.0", "::"} and not args.allowed_host:
        parser.error("a wildcard bind address requires --allowed-host")
    if any("*" in value for value in args.allowed_host):
        parser.error("--allowed-host requires an exact HTTP Host header value")

    config = HealthConfig(
        master_state_path=args.master_state,
        state_path=args.state,
        cache_path=args.cache,
        timezone=args.timezone,
    )

    server = create_mcp_server(
        config=config,
        allow_records=args.allow_records,
        allow_sync=args.allow_sync,
        sync_trigger_socket=args.sync_trigger_socket,
    )

    run_id = ops_journal.new_run_id()
    start = time.monotonic()
    ops_journal.emit("mcp", "started", run_id=run_id)
    outcome = "cancelled"
    try:
        if args.transport == "stdio":
            result = run_stdio_server(server)
        else:
            host = args.host or "127.0.0.1"
            port = args.port or 8000
            authority = f"[{host}]" if ":" in host else host
            bind_host_header = authority if port == 80 else f"{authority}:{port}"
            result = _run_http_server(server, host, port, [bind_host_header, *args.allowed_host])
        outcome = "ok" if result == 0 else "error"
        return result
    except Exception:
        outcome = "error"
        raise
    finally:
        ops_journal.emit(
            "mcp",
            "finished",
            run_id=run_id,
            outcome=outcome,
            duration_ms=int((time.monotonic() - start) * 1000),
        )


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import contextlib
import re
import time
from pathlib import Path
from typing import NotRequired, TypedDict, Unpack, cast

from . import ops_journal
from .account_operations import health_status
from .catalog_application import DiscoveryRequest, discovery_inventory
from .client import SamsungHealthClient, SamsungHealthLocalClient
from .config import HealthConfig
from .exceptions import SamsungHealthError, UsageError
from .local_operations import refresh_status
from .mcp_context import call_run_id, call_stats
from .mcp_contracts import ToolContracts, ToolInfo
from .state import StateStore
from .sync_control import connection_status
from .sync_control import request as sync_request

MAX_IDENTIFIER_LENGTH = 100
MAX_DATE_LENGTH = 30
_MANIFEST_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")


class InventoryRequest(TypedDict, total=False):
    manifest_id: str | None
    group: str | None
    query: str | None
    field: str | None
    limit: int
    offset: int


class AnalyzeRequest(TypedDict):
    health_type: str
    period: NotRequired[str | None]
    latest: NotRequired[bool]
    since: NotRequired[str | None]
    until: NotRequired[str | None]
    all_history: NotRequired[bool]
    compare: NotRequired[str | None]
    group_by: NotRequired[str | None]
    field: NotRequired[str | None]


class RecordsRequest(TypedDict):
    manifest_id: str
    since: NotRequired[str | None]
    until: NotRequired[str | None]
    limit: NotRequired[int]
    offset: NotRequired[int]
    field: NotRequired[str | None]
    fields: NotRequired[list[str] | None]


def _invalid_optional_manifest_id(manifest_id: str | None) -> bool:
    return bool(
        manifest_id
        and (
            len(manifest_id) > MAX_IDENTIFIER_LENGTH
            or not _MANIFEST_ID_PATTERN.fullmatch(manifest_id)
        )
    )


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
        self.tools = ToolContracts(
            {
                "status": self._tool_status,
                "types": self._tool_types,
                "inventory": self._tool_inventory,
                "query": self._tool_query,
                "analyze": self._tool_analyze,
                "summary": self._tool_summary,
                "sync_status": self._tool_sync_status,
                "read_records": self._tool_read_records,
                "sync": self._tool_sync,
            },
            allow_records=allow_records,
            allow_sync=allow_sync,
            refresh_enabled=bool(sync_trigger_socket),
        )

    def _tool_status(self, **_kwargs: object) -> object:
        return {
            **health_status(StateStore(self.config.state_path)),
            "master_state_present": self.config.master_state_path.exists(),
        }

    def _tool_types(self, query: str | None = None, **_kwargs: object) -> object:
        if query and (
            len(query) > MAX_IDENTIFIER_LENGTH or not _MANIFEST_ID_PATTERN.fullmatch(query)
        ):
            raise UsageError("invalid manifest query parameter")
        with SamsungHealthLocalClient(config=self.config) as client:
            return client.types(query=query)

    def _tool_inventory(self, **request: Unpack[InventoryRequest]) -> object:
        manifest_id, group = request.get("manifest_id"), request.get("group")
        query, field = request.get("query"), request.get("field")
        limit, offset = request.get("limit", 50), request.get("offset", 0)
        if _invalid_optional_manifest_id(manifest_id):
            raise UsageError("invalid manifest ID parameter")
        with SamsungHealthLocalClient(config=self.config) as client:
            return discovery_inventory(
                client.cache,
                self.config.cache_path,
                self.allow_records,
                DiscoveryRequest(manifest_id, group, query, field, limit, offset),
            )

    def _tool_query(self, sql: str, tables: list[str], since: str, until: str) -> object:
        from .sql_worker import run_query_worker

        return run_query_worker(self.config, sql=sql, tables=tables, since=since, until=until)

    def _tool_analyze(self, **request: Unpack[AnalyzeRequest]) -> object:
        health_type = request["health_type"]
        period, latest = request.get("period"), request.get("latest", False)
        since, until = request.get("since"), request.get("until")
        all_history, compare = request.get("all_history", False), request.get("compare")
        group_by, field = request.get("group_by"), request.get("field")
        if (
            not health_type
            or len(health_type) > MAX_IDENTIFIER_LENGTH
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
                _stats=call_stats.get(),
            )

    def _tool_summary(self, day: str | None = None, **_kwargs: object) -> object:
        if day and len(day) > MAX_DATE_LENGTH:
            raise UsageError("invalid date parameter length")
        with SamsungHealthLocalClient(config=self.config) as client:
            return client.summary(day=day)

    def _tool_sync_status(self, refresh: bool = False, **_kwargs: object) -> object:
        refresh_run: dict[str, object] = {}
        if refresh:
            run_id = call_run_id.get()
            ops_journal.emit("mcp", "refresh_requested", run_id=run_id, outcome="accepted")
            try:
                if not self.sync_trigger_socket:
                    raise UsageError("Background refresh is not configured.")
                refresh_run = self._request_refresh()
            except BaseException:
                ops_journal.emit("mcp", "refresh_queued", run_id=run_id, outcome="rejected")
                raise
            ops_journal.emit("mcp", "refresh_queued", run_id=run_id, outcome="accepted")
        with SamsungHealthLocalClient(config=self.config) as client:
            worker_status = None
            if self.sync_trigger_socket:
                with contextlib.suppress(OSError, ValueError):
                    worker_status = sync_request(self.sync_trigger_socket, "GET", "/sync/status")
            return {
                **refresh_status(client.cache),
                "connection": connection_status(
                    worker_status, configured=bool(self.sync_trigger_socket)
                ),
                "refresh_accepted": refresh,
                **({"refresh_run_id": refresh_run["run_id"]} if refresh else {}),
            }

    def _request_refresh(self) -> dict[str, object]:
        try:
            return sync_request(cast(str | Path, self.sync_trigger_socket), "POST", "/sync")
        except (OSError, ValueError) as exc:
            raise SamsungHealthError(
                "Refresh request failed; check that the local refresh service is running and accessible."
            ) from exc

    def _tool_read_records(self, **request: Unpack[RecordsRequest]) -> object:
        manifest_id = request["manifest_id"]
        since, until = request.get("since"), request.get("until")
        limit, offset = request.get("limit", 20), request.get("offset", 0)
        field, fields = request.get("field"), request.get("fields")
        if (
            not manifest_id
            or len(manifest_id) > MAX_IDENTIFIER_LENGTH
            or not _MANIFEST_ID_PATTERN.fullmatch(manifest_id)
        ):
            raise UsageError("invalid manifest_id parameter")
        from .local_records import read_records

        with SamsungHealthLocalClient(config=self.config) as client:
            return read_records(
                client.cache,
                self.config,
                manifest_id,
                {
                    "since": since,
                    "until": until,
                    "limit": limit,
                    "offset": offset,
                    "field": field,
                    "fields": fields,
                },
            )

    def _tool_sync(
        self,
        manifest_id: str | None = None,
        force: bool = False,
        **_kwargs: object,
    ) -> object:
        if _invalid_optional_manifest_id(manifest_id):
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


def list_registered_tools(server: SamsungHealthMcpServer) -> list[ToolInfo]:
    return server.tools.list_tools()


def invoke_tool(
    server: SamsungHealthMcpServer, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    if (
        call_run_id.get() is not None
        or not server.tools.has_tool(name)
        or not ops_journal.configured()
    ):
        return server.tools.call_tool(name, arguments)
    run_id = ops_journal.new_run_id()
    token = call_run_id.set(run_id)
    stats: dict[str, int] = {}
    stats_token = call_stats.set(stats)
    start = time.monotonic()
    outcome = "cancelled"
    try:
        result = server.tools.call_tool(name, arguments)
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
        call_stats.reset(stats_token)
        call_run_id.reset(token)

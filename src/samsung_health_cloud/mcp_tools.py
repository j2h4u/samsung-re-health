from __future__ import annotations

import re
import time
from pathlib import Path
from typing import cast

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
from .sync_control import request as sync_request

MAX_IDENTIFIER_LENGTH = 100
MAX_DATE_LENGTH = 30
_MANIFEST_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")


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

    def _tool_inventory(  # noqa: PLR0913 - MCP tool arguments mirror its public schema.
        self,
        *,
        manifest_id: str | None = None,
        group: str | None = None,
        query: str | None = None,
        field: str | None = None,
        limit: int = 50,
        offset: int = 0,
        **_kwargs: object,
    ) -> object:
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

    def _tool_analyze(  # noqa: PLR0913 - MCP tool arguments mirror its public schema.
        self,
        *,
        health_type: str,
        period: str | None = None,
        latest: bool = False,
        since: str | None = None,
        until: str | None = None,
        all_history: bool = False,
        compare: str | None = None,
        group_by: str | None = None,
        field: str | None = None,
        **_kwargs: object,
    ) -> object:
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
                **({"_stats": call_stats.get()} if call_stats.get() is not None else {}),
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
            return {
                **refresh_status(client.cache),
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

    def _tool_read_records(  # noqa: PLR0913 - MCP tool arguments mirror its public schema.
        self,
        *,
        manifest_id: str,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        offset: int = 0,
        field: str | None = None,
        fields: list[str] | None = None,
        **_kwargs: object,
    ) -> object:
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
                since=since,
                until=until,
                limit=limit,
                offset=offset,
                field=field,
                fields=fields,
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

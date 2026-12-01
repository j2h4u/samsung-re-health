from __future__ import annotations

import re
import socket
import time
from pathlib import Path
from typing import Any

from . import ops_journal
from .client import SamsungHealthClient, SamsungHealthLocalClient
from .config import HealthConfig
from .exceptions import SamsungHealthError, UsageError
from .mcp_context import _call_run_id, _call_stats
from .mcp_contracts import ToolContracts
from .metric_definitions import field_selection_policy, load_registry
from .metric_discovery import discover, measurement_forms
from .serialization import project_numeric_fields, redact_raw_records
from .state import StateStore

_MANIFEST_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")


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
            selected, resolved = self._approved_record_fields(client, types, field, fields)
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

    def _approved_record_fields(
        self,
        client: SamsungHealthLocalClient,
        types: list[dict[str, Any]],
        field: str | None,
        fields: list[str] | None,
    ) -> tuple[list[str] | None, str | None]:
        if field is not None and fields is not None:
            raise UsageError("choose field or fields, not both")
        selected = [field] if field is not None else fields
        resolved = None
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
            policies = {item: field_selection_policy(resolved, item, schemas) for item in selected}
            if "invalid" in policies.values():
                raise UsageError("field selection is not approved for this manifest and field")
            observed = client.cache.numeric_fields(
                resolved, [item for item, policy in policies.items() if policy == "observed"]
            )
            if any(
                policy == "observed" and item not in observed for item, policy in policies.items()
            ):
                raise UsageError("field selection is not approved for this manifest and field")
        return selected, resolved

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
    return server.tools.list_tools()


def invoke_tool(
    server: SamsungHealthMcpServer, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    if (
        _call_run_id.get() is not None
        or not server.tools.has_tool(name)
        or not ops_journal.configured()
    ):
        return server.tools.call_tool(name, arguments)
    run_id = ops_journal.new_run_id()
    token = _call_run_id.set(run_id)
    stats: dict[str, int] = {}
    stats_token = _call_stats.set(stats)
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
        _call_stats.reset(stats_token)
        _call_run_id.reset(token)

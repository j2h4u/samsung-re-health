import asyncio

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from samsung_health_cloud import ops_journal
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.mcp_transport import build_sdk_server


@pytest.fixture
def events(monkeypatch):
    recorded = []
    monkeypatch.setattr(ops_journal, "configured", lambda: True)
    monkeypatch.setattr(
        ops_journal, "emit", lambda component, event, **kw: recorded.append((event, kw))
    )
    return recorded


def test_tool_and_refresh_events_are_private_and_correlated(events, monkeypatch):
    from samsung_health_cloud.mcp_server import SamsungHealthMcpServer

    monkeypatch.setattr(SamsungHealthMcpServer, "_tool_status", lambda self: {"private": "secret"})
    server = create_mcp_server()
    assert invoke_tool(server, "status", {})["ok"]
    assert events[-1][1]["outcome"] == "ok"
    assert "secret" not in str(events)
    events.clear()
    assert not invoke_tool(server, "sync_status", {"refresh": True})["ok"]
    assert [event for event, _ in events] == ["refresh_requested", "refresh_queued", "tool_call"]
    assert len({entry["run_id"] for _, entry in events}) == 1
    assert [entry["outcome"] for _, entry in events] == ["accepted", "rejected", "error"]

    events.clear()
    result = invoke_tool(server, "types", {"query": "private secret"})
    assert not result["ok"]
    assert "private secret" not in str(events)
    assert events[0][1]["tool"] == "types"


def test_sdk_validation_and_cancellation_are_recorded(events):
    server = create_mcp_server()
    official = build_sdk_server(server)
    handler = official.request_handlers[CallToolRequest]

    async def run():
        invalid = CallToolRequest(
            params=CallToolRequestParams(name="status", arguments={"secret": "value"})
        )
        result = await handler(invalid)
        assert result.root.isError
        assert events[-1][1]["outcome"] == "error"
        assert "secret" not in str(events)

        # The wrapper retains its registered SDK handler; cancel while it waits for a worker.
        from unittest.mock import patch

        import anyio

        original_run_sync = anyio.to_thread.run_sync

        async def cancel_worker(func, *args, **kwargs):
            if func is invoke_tool:
                raise asyncio.CancelledError
            return await original_run_sync(func, *args, **kwargs)

        request = CallToolRequest(params=CallToolRequestParams(name="status", arguments={}))
        with (
            patch.object(anyio.to_thread, "run_sync", cancel_worker),
            pytest.raises(asyncio.CancelledError),
        ):
            await handler(request)
        assert events[-1][1]["outcome"] == "cancelled"

    asyncio.run(run())


def test_grouped_analysis_emits_phase_stats(tmp_path, monkeypatch, events):
    from conftest import seed_published_catalog

    from samsung_health_cloud import HealthConfig
    from samsung_health_cloud.cache import HealthCache

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    HealthCache(path).upsert_documents(
        "com.samsung.health.weight",
        [{"data": {"datauuid": "w1", "start_time": 1704110400000, "weight": 70}}],
    )
    monkeypatch.setattr(ops_journal, "configured", lambda: True)
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(
        server,
        "analyze",
        {
            "health_type": "weight",
            "field": "weight",
            "since": "2024-01-01",
            "until": "2024-01-01",
            "group_by": "day",
        },
    )
    assert result["ok"]
    assert events[-1][1]["records_processed"] == 1
    assert events[-1][1]["read_ms"] >= 0
    assert events[-1][1]["compute_ms"] >= 0
    assert "records_processed" not in result["data"]

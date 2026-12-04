from pathlib import Path

from conftest import seed_published_catalog
from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool


def _object_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError("expected an object")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise AssertionError("expected string object keys")
        result[key] = item
    return result


def test_mcp_analyze_tool_against_local_cache(tmp_path: Path):
    db_path = tmp_path / "test.sqlite3"
    cache = HealthCache(db_path)
    cache.upsert_documents(
        "com.samsung.health.sleep",
        [
            {
                "data": {
                    "datauuid": "sleep-1",
                    "start_time": 1700000000000,
                    "end_time": 1700028800000,
                    "efficiency": 85,
                },
                "files": [],
                "downloadUrls": [],
                "needToDecrypt": False,
            }
        ],
    )
    config = HealthConfig(cache_path=db_path)
    server = create_mcp_server(config=config)

    res = invoke_tool(server, "analyze", {"health_type": "sleep", "latest": True})
    assert res["ok"] is True
    data = _object_dict(res["data"])
    assert data["available"] is True
    assert data["reported_efficiency_percent"] == 85
    assert "calculations" in data


def test_mcp_types_and_status_tools(tmp_path: Path):
    cache_path = tmp_path / "empty.sqlite3"
    seed_published_catalog(cache_path)
    config = HealthConfig(cache_path=cache_path)
    server = create_mcp_server(config=config)

    types_res = invoke_tool(server, "types", {})
    assert types_res["ok"] is True
    types = types_res["data"]
    assert isinstance(types, list)
    assert len(types) >= 10

    status_res = invoke_tool(server, "sync_status", {})
    assert status_res["ok"] is True
    status = _object_dict(status_res["data"])
    assert "records" in status

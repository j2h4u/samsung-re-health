import base64
import gzip
import json

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool, list_registered_tools
from samsung_health_cloud.serialization import redact_secrets


def packed(value):
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def test_inventory_serializes_enum_keys_and_redacts_nested_secrets(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.health.sleep_stage"
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(server, "inventory", {"manifest_id": manifest})
    assert result["ok"], result
    table = next(
        table for table in result["data"]["sql_tables"] if table["name"].endswith("_intervals")
    )
    stage = next(column for column in table["columns"] if column["name"] == "stage")
    assert stage["enum"]["40003"] == "deep"
    assert redact_secrets({40003: {"access_token": "secret", "password_hint": "secret"}}) == {
        "40003": {"access_token": "<redacted>", "password_hint": "<redacted>"}
    }


def test_query_discovery_join_and_invalid_inputs(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    stress = "com.samsung.shealth.stress"
    exercise = "com.samsung.health.exercise"
    with cache._connect() as db:
        db.executemany("INSERT INTO manifests VALUES (?, 1, 1, '')", [(stress,), (exercise,)])
    t = 1700000000000
    cache.upsert_documents(
        stress,
        [
            {
                "data": {
                    "start_time": t,
                    "end_time": t,
                    "binning_data": packed([{"start_time": t, "score": 23}]),
                },
                "files": [],
            }
        ],
    )
    cache.upsert_documents(
        exercise,
        [
            {
                "data": {
                    "start_time": t,
                    "end_time": t,
                    "live_data": packed([{"start_time": t, "percent_of_vo2max": 70}]),
                },
                "files": [],
            }
        ],
    )
    config = HealthConfig(cache_path=path)
    disabled = create_mcp_server(config)
    assert "query" not in {tool["name"] for tool in list_registered_tools(disabled)}
    assert invoke_tool(disabled, "query", {})["error"]["code"] == "tool_not_found"
    server = create_mcp_server(config, allow_records=True)
    for manifest, name in ((stress, "stress_points"), (exercise, "exercise_points")):
        detail = invoke_tool(server, "inventory", {"manifest_id": manifest})["data"]
        assert name in {table["name"] for table in detail["sql_tables"]}
    args = {
        "sql": "SELECT s.score, e.percent_of_vo2max FROM stress_points s JOIN exercise_points e ON s.time_ms = e.time_ms",
        "tables": ["stress_points", "exercise_points"],
        "since": "2023-11-14",
        "until": "2023-11-14",
    }
    result = invoke_tool(server, "query", args)
    assert result["ok"], result
    assert result["data"] == {
        "columns": ["score", "percent_of_vo2max"],
        "rows": [[23, 70]],
        "truncated": False,
        "timezone": "UTC",
    }
    for update in (
        {"tables": []},
        {"tables": ["stress_points", "stress_points"]},
        {"tables": ["unknown"]},
        {"since": "bad"},
        {"since": "2024-01-01"},
        {"sql": "x" * 4097},
        {"sql": "DELETE FROM stress_points"},
    ):
        invalid = invoke_tool(server, "query", {**args, **update})
        assert not invalid["ok"], (update, invalid)

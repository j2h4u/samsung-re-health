import base64
import gzip
import json
import pathlib
from contextlib import closing
from typing import cast

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool, list_registered_tools
from samsung_health_cloud.serialization import redact_secrets


def test_redact_secrets_hides_sensitive_containers_but_preserves_presence():
    assert redact_secrets(
        {
            "credential_details": {"value": "secret"},
            "password_history": ["secret"],
            "token_present": True,
            "password_hint": "",
        }
    ) == {
        "credential_details": "<redacted>",
        "password_history": "<redacted>",
        "token_present": True,
        "password_hint": "",
    }


def obj(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def items(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [obj(item) for item in cast(list[object], value)]


def packed(value: object) -> str:
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def test_stored_stream_without_description_is_discoverable_and_queryable(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    manifest = "com.samsung.health.unregistered_goal"
    cache = HealthCache(path)
    cache.upsert_documents(
        manifest,
        [
            {
                "authorization": "private envelope",
                "data": {
                    "goal_value": 123,
                    "goal_type_id": 23,
                    "intensity": "moderate",
                    "options": [{"value": 17, "deviceUuid": "private device"}],
                },
            }
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    overview = invoke_tool(server, "inventory", {})
    assert manifest in cast(
        list[str], obj(obj(overview["data"])["discovery"])["stored_without_schema"]
    )
    inventory = invoke_tool(server, "inventory", {"manifest_id": manifest})
    assert inventory["ok"], inventory
    table = next(
        table
        for table in items(obj(inventory["data"])["sql_tables"])
        if table.get("source") == "raw_record"
    )
    name = table["name"]
    assert isinstance(name, str)
    result = invoke_tool(
        server,
        "query",
        # Missing source timestamps still allow the record to be queried.
        {
            # S608: the interpolated table name is read from this local published catalog fixture.
            "sql": f"SELECT start_time_ms, json_extract(data, '$.goal_value'), json_extract(data, '$.goal_type_id'), json_extract(data, '$.intensity'), json_extract(item.value, '$.value'), json_extract(item.value, '$.deviceUuid'), json_extract(data, '$.authorization') FROM {name}, json_each(data, '$.options') AS item",  # noqa: S608
            "tables": [name],
            "since": "2024-01-01",
            "until": "2024-01-01",
        },
    )
    assert result["ok"], result
    assert obj(result["data"])["rows"] == [[None, 123, 23, "moderate", 17, None, None]]


def test_stress_score_categories_follow_samsung_display_ranges(tmp_path: pathlib.Path):
    manifest = "com.samsung.shealth.stress"
    cache = HealthCache(tmp_path / "cache.sqlite3")
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    t = 1700000000000
    cases = [
        (0, "Relaxed"),
        (10, "Relaxed"),
        (10.1, "Low"),
        (20, "Low"),
        (20.1, "Moderate"),
        (80, "Moderate"),
        (80.1, "High"),
        (100, "High"),
        (-1, None),
        (101, None),
        (None, None),
    ]
    points = [
        {"start_time": t + i, "score": score, "level": i % 2} for i, (score, _) in enumerate(cases)
    ]
    cache.upsert_documents(
        manifest,
        [{"data": {"start_time": t, "end_time": t + len(points), "binning_data": packed(points)}}],
    )
    server = create_mcp_server(
        HealthConfig(cache_path=tmp_path / "cache.sqlite3"), allow_records=True
    )
    field = "binning_data.score"
    window = {"since": "2023-11-14", "until": "2023-11-14"}
    inventory = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})
    analysis = invoke_tool(
        server, "analyze", {"health_type": manifest, "field": field, "group_by": "day", **window}
    )
    assert inventory["ok"] and analysis["ok"], (inventory, analysis)
    scale = obj(obj(obj(analysis["data"])["category_scales"])["points"])
    assert scale == obj(obj(inventory["data"])["category_scales"])["points"]
    assert scale["source_kind"] == "derived_from_score"
    overview = invoke_tool(server, "inventory", {"manifest_id": manifest})
    form = next(f for f in items(obj(overview["data"])["measurement_forms"]) if f["field"] == field)
    assert obj(form["category_scales"])["points"] == scale
    bucket = items(obj(analysis["data"])["buckets"])[0]
    assert bucket["count"] == 10
    assert obj(bucket["category_distributions"])["points"] == {
        "rated_count": 8,
        "total_count": 11,
        "missing_count": 1,
        "unknown_count": 2,
        "invalid_count": 0,
        "categories": [
            {"label": label, "count": 2, "share": 0.25}
            for label in ("Relaxed", "Low", "Moderate", "High")
        ],
    }
    result = invoke_tool(
        server,
        "query",
        {
            "sql": "SELECT score, score_category, score_status FROM stress_points ORDER BY time_ms",
            "tables": ["stress_points"],
            **window,
        },
    )
    assert result["ok"], result
    assert obj(result["data"])["rows"] == [
        [score, label, "rated" if label else "missing" if score is None else "unknown"]
        for score, label in cases
    ]


def test_antioxidant_categories_use_published_bounds_and_keep_source_level(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.health.antioxidant"
    table = "com_samsung_health_antioxidant_scalars"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {"path": [field], "type": "int"} for field in ("antioxidant", "level")
                        ]
                    }
                },
            }
        )
    )
    t = 1704067200000
    scores = (49, 50, 74, 75, 100, 101)
    cache.upsert_documents(
        manifest,
        [
            {"data": {"datauuid": str(i), "start_time": t + i, "antioxidant": score}}
            for i, score in enumerate(scores)
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    window = {"since": "2024-01-01", "until": "2024-01-01"}

    def call(tool: str, args: dict[str, object]) -> dict[str, object]:
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return obj(result["data"])

    detail = call("inventory", {"manifest_id": manifest, "field": "antioxidant"})
    scale = obj(obj(detail["category_scales"])["records"])
    assert scale["source_kind"] == "derived_from_score"
    assert [x["maximum_inclusive"] for x in items(scale["ordered_categories"])] == [
        False,
        False,
        True,
    ]
    summary = call(
        "analyze", {"health_type": manifest, "field": "antioxidant", "group_by": "day", **window}
    )
    distribution = obj(obj(items(summary["buckets"])[0]["category_distributions"])["records"])
    assert distribution["unknown_count"] == 1
    assert [x["count"] for x in items(distribution["categories"])] == [1, 2, 2]
    data = call(
        "query",
        {
            # S608: table is resolved from this local manifest's inventory fixture.
            "sql": f"SELECT antioxidant, level, antioxidant_category FROM {table} ORDER BY time_ms",  # noqa: S608
            "tables": [table],
            **window,
        },
    )
    labels = ("Very low", "Low", "Low", "Adequate", "Adequate", None)
    assert data["rows"] == [
        [score, None, label] for score, label in zip(scores, labels, strict=True)
    ]


def test_inventory_serializes_enum_keys_and_redacts_nested_secrets(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.health.sleep_stage"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(server, "inventory", {"manifest_id": manifest})
    assert result["ok"], result
    table = next(
        table
        for table in items(obj(result["data"])["sql_tables"])
        if isinstance(table["name"], str) and table["name"].endswith("_intervals")
    )
    stage = next(column for column in items(table["columns"]) if column["name"] == "stage")
    assert obj(stage["enum"])["40003"] == "deep"
    assert redact_secrets({40003: {"access_token": "secret", "password_hint": "secret"}}) == {
        "40003": {"access_token": "<redacted>", "password_hint": "<redacted>"}
    }


def test_query_discovery_join_and_invalid_inputs(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    stress = "com.samsung.shealth.stress"
    exercise = "com.samsung.health.exercise"
    with closing(cache._connect()) as db, db:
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
    assert obj(invoke_tool(disabled, "query", {})["error"])["code"] == "tool_not_found"
    server = create_mcp_server(config, allow_records=True)
    for manifest, name in ((stress, "stress_points"), (exercise, "exercise_points")):
        detail = obj(invoke_tool(server, "inventory", {"manifest_id": manifest})["data"])
        assert name in {table["name"] for table in items(detail["sql_tables"])}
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

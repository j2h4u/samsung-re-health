import json

from conftest import seed_published_catalog

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_discovery import field_selection_policy

WEIGHT = "com.samsung.health.weight"
SCORE = "com.samsung.shealth.vitality_score"


def test_discovery_and_selected_records(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    cache.upsert_documents(
        WEIGHT,
        [
            {
                "data": {"start_time": 1700000000000, "body_fat": 22.5, "private_note": "secret"},
                "files": [],
            }
        ],
    )
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()

    def field(name, description):
        return {
            "path": [name],
            "type": "float",
            "attributes": {},
            "descriptions": [{"text": description, "attributes": {}}],
            "formula": None,
        }

    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    WEIGHT: {
                        "schema_revision": 4,
                        "manifest_version": 2,
                        "provenance": "samsung_manifest_xml",
                        "fields": [
                            field("body_fat", "Body fat percentage"),
                            field("body_fat_mass", "Fat mass"),
                        ],
                    },
                    SCORE: {
                        "schema_revision": 1,
                        "provenance": "samsung_manifest_xml",
                        "fields": [field("total_score", "Energy score")],
                    },
                    "unknown.type": {"fields": [field("odd_field", "Mystery body fat")]},
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)

    def call(tool, args):
        return invoke_tool(server, tool, args)["data"]

    assert call("inventory", {})["records"] == 1
    assert call("inventory", {"manifest_id": "weight"})["records"] == 1
    assert call("inventory", {"query": "energy score"})["matches"][0]["field"] == "total_score"
    assert call("inventory", {"group": "Healthcare"})["types"] == [WEIGHT]
    assert call("inventory", {"group": "Ungrouped"})["types"] == ["unknown.type"]
    matches = call("inventory", {"query": " BODY-fat "})["matches"]
    assert call("inventory", {"query": "Body—Fat"})["matches"] == matches
    assert matches[0]["manifest_id"] == WEIGHT and matches[0]["field"] == "body_fat"
    assert {m["manifest_id"] for m in matches} == {WEIGHT, "unknown.type"}
    detail = call("inventory", {"manifest_id": WEIGHT, "field": "body_fat"})
    assert detail["unit"] == "percent" and detail["schema_revision"] == 4
    assert detail["formula"]["expression"] == "body fat mass / total body mass * 100"
    assert detail["local"]["available"] and detail["read_records"]["available"]
    score = call("inventory", {"manifest_id": SCORE, "field": "total_score"})
    assert not score["local"]["available"] and not score["read_records"]["available"]
    assert score["energy_score"]["components"] == ["sleep", "activity", "heart rate"]
    record = call("read_records", {"manifest_id": "weight", "field": "body_fat", "limit": 1})[
        "records"
    ][0]
    assert record == {"start_time": 1700000000000, "body_fat": 22.5}
    assert not invoke_tool(
        server, "read_records", {"manifest_id": "weight", "field": "private_note"}
    )["ok"]
    disabled = create_mcp_server(HealthConfig(cache_path=path))
    assert not invoke_tool(disabled, "inventory", {"manifest_id": WEIGHT, "field": "body_fat"})[
        "data"
    ]["read_records"]["available"]
    registry.unlink()
    assert call("inventory", {})["discovery"]["registry"] == "unavailable"


def test_multiple_numeric_fields_and_pagination(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    cache.upsert_documents(
        WEIGHT,
        [
            {
                "data": {
                    "datauuid": "b",
                    "start_time": 1700000000000,
                    "weight": 70,
                    "body_fat": 20.5,
                    "body_fat_mass": 14,
                    "device_weight": 42,
                    "weight_note": 123,
                    "private_weight": 999,
                    "weight_tags": 7,
                    "dynamic_active_time": 25,
                },
                "files": [],
            },
            {
                "data": {
                    "datauuid": "a",
                    "start_time": 1700000000000,
                    "weight": 71,
                    "body_fat": None,
                    "body_fat_mass": "unknown",
                },
                "files": [],
            },
            {
                "data": {
                    "datauuid": "c",
                    "start_time": 1700100000000,
                    "weight": 72,
                    "body_fat": 21,
                    "body_fat_mass": 15,
                },
                "files": [],
            },
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    args = {
        "manifest_id": "weight",
        "fields": ["weight", "body_fat", "body_fat_mass"],
        "since": "2023-11-14",
        "until": "2023-11-14",
        "limit": 1,
    }
    first = invoke_tool(server, "read_records", args)["data"]
    second = invoke_tool(server, "read_records", {**args, "offset": 1})["data"]
    assert first["next_offset"] == 1
    assert [first["records"][0], second["records"][0]] == [
        {"start_time": 1700000000000, "weight": 71, "body_fat": None, "body_fat_mass": None},
        {"start_time": 1700000000000, "weight": 70, "body_fat": 20.5, "body_fat_mass": 14},
    ]
    assert invoke_tool(server, "inventory", {"manifest_id": WEIGHT, "field": "body_fat_mass"})[
        "data"
    ]["field_selection"]
    for field in (
        "device_weight",
        "weight_note",
        "private_weight",
        "weight_tags",
        "missing",
        "datauuid",
    ):
        assert not invoke_tool(server, "read_records", {"manifest_id": "weight", "field": field})[
            "ok"
        ]
    observed = invoke_tool(
        server, "read_records", {"manifest_id": "weight", "field": "dynamic_active_time"}
    )
    assert observed["ok"]
    detail = invoke_tool(
        server, "inventory", {"manifest_id": WEIGHT, "field": "dynamic_active_time"}
    )["data"]
    assert (
        detail["field_selection"]
        and detail["read_records"]["reason"] == "Select this field in read_records"
    )
    for fields in ([], ["weight", "weight"], ["weight", 1]):
        assert not invoke_tool(server, "read_records", {"manifest_id": "weight", "fields": fields})[
            "ok"
        ]
    assert not invoke_tool(
        server, "read_records", {"manifest_id": "weight", "field": "weight", "fields": ["body_fat"]}
    )["ok"]
    default = invoke_tool(server, "read_records", {"manifest_id": "weight", "limit": 1})["data"][
        "records"
    ][0]
    assert default["datauuid"] == "[REDACTED]" and default["weight"] == 71


def test_other_measurement_streams(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    cases = {
        "com.samsung.health.sleep": {"sleep_duration": 100, "sleep_score": 88, "efficiency": 0.9},
        "com.samsung.shealth.step_daily_trend": {"count": 20, "distance": 10, "calorie": 5},
        "com.samsung.health.exercise": {
            "duration": 90,
            "distance": 15,
            "mean_heart_rate": 110,
            "mean_cadence": 160,
        },
        WEIGHT: {
            "height": 170,
            "muscle_mass": 25,
            "skeletal_muscle_mass": 22,
            "total_body_water": 30,
        },
    }
    for manifest, values in cases.items():
        cache.upsert_documents(
            manifest, [{"data": {"start_time": 1700000000000, **values}, "files": []}]
        )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    for manifest, values in cases.items():
        result = invoke_tool(
            server, "read_records", {"manifest_id": manifest, "fields": list(values)}
        )
        assert result["ok"], result
        assert result["data"]["records"] == [{"start_time": 1700000000000, **values}]


def test_declared_generic_rate_statistics_require_observed_numeric_values(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    manifest = "com.samsung.health.respiratory_rate"
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, ?, ?, ?)", (manifest, 1, 1, ""))
    cache.upsert_documents(
        manifest,
        [{"data": {"start_time": 1700000000000, "average": 15, "min": "unknown"}, "files": []}],
    )
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {"path": [field], "type": "float"}
                            for field in ("average", "min", "max")
                        ]
                    }
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(server, "read_records", {"manifest_id": manifest, "field": "average"})
    assert result["ok"]
    assert result["data"]["records"] == [{"start_time": 1700000000000, "average": 15}]
    for field in ("min", "max", "private_average", "mean"):
        assert not invoke_tool(server, "read_records", {"manifest_id": manifest, "field": field})[
            "ok"
        ]
    declared = {"fields": [{"path": ["average"], "type": "float"}]}
    for other in (
        "com.samsung.health.private_rate",
        "com.samsung.health.profile",
        "other.foo_rate",
    ):
        assert field_selection_policy(other, "average", {other: declared}) == "invalid"
    assert (
        field_selection_policy(
            manifest, "average", {manifest: {"fields": [{"path": ["average"], "type": "string"}]}}
        )
        == "invalid"
    )

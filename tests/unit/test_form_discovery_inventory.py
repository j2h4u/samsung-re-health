import json

from conftest import seed_published_catalog

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_discovery import field_detail, field_selection_policy


def test_forms_are_discoverable_without_registry_or_payload_decode(tmp_path):
    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(server, "inventory", {"manifest_id": "heart_rate"})["data"]
    form = next(f for f in result["measurement_forms"] if f["field"] == "binning_data.heart_rate")
    assert form == {
        "field": "binning_data.heart_rate",
        "shape": "intervals",
        "source": "binning_data",
        "time_basis": "instant",
        "provenance": "observed_local_payload",
        "grouped_analysis_supported": True,
    }
    detail = invoke_tool(
        server, "inventory", {"manifest_id": result["manifest_id"], "field": form["field"]}
    )["data"]
    assert detail["local"]["available"] is None
    assert detail["measurement_form"]["provenance"] == "observed_local_payload"
    matches = invoke_tool(server, "inventory", {"query": form["field"]})["data"]["matches"]
    assert any(m["manifest_id"] == result["manifest_id"] for m in matches)
    assert (
        next(m for m in matches if m["manifest_id"] == result["manifest_id"])["provenance"]
        == "observed_local_payload"
    )
    assert all(m["manifest_id"] != "com.samsung.shealth.stress" for m in matches)

    exercise = invoke_tool(server, "inventory", {"manifest_id": "exercise"})["data"]
    relative = next(
        f
        for f in exercise["measurement_forms"]
        if f["field"] == "additional_internal.Myotest.asymmetry.chart_data"
    )
    assert relative["time_basis"] == "relative" and relative["time_field"] == "duration"
    assert not relative["grouped_analysis_supported"]
    detail = invoke_tool(
        server, "inventory", {"manifest_id": exercise["manifest_id"], "field": relative["field"]}
    )["data"]
    assert detail["local"]["available"] is None
    assert detail["measurement_form"]["time_basis"] == "relative"
    assert not detail["grouped_analysis_supported"]


def test_floors_count_selection_requires_observed_numeric_value(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    manifest = "com.samsung.shealth.tracker.floors_day_summary"
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "provenance": "samsung_manifest_xml",
                        "fields": [
                            {
                                "path": ["floor_count"],
                                "type": "int",
                                "descriptions": [{"text": "Floor count of the day"}],
                            }
                        ],
                    }
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    args = {"manifest_id": manifest, "field": "floor_count"}
    detail = invoke_tool(server, "inventory", args)["data"]
    assert detail["unit"] == "count" and not detail["field_selection"]
    cache.upsert_documents(manifest, [{"data": {"floor_count": 4, "day_time": 1700006400000}}])
    detail = invoke_tool(server, "inventory", args)["data"]
    assert (
        detail["field_selection"] and detail["description"][0]["text"] == "Floor count of the day"
    )
    assert field_selection_policy("another.manifest", "floor_count", {}) == "invalid"


def test_recovery_form_units_in_list_search_and_detail(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    manifest = "com.samsung.shealth.exercise.recovery_heart_rate"
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    field = "heart_rate.chart_data.heart_rate"
    result = invoke_tool(server, "inventory", {"manifest_id": manifest})["data"]
    form = next(item for item in result["measurement_forms"] if item["field"] == field)
    assert (form["unit"], form["collection_path"], form["time_field"]) == (
        "bpm",
        "chart_data",
        "start_time",
    )
    detail = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
    assert detail["unit"] == "bpm" and detail["local"]["available"] is None
    matches = invoke_tool(server, "inventory", {"query": field})["data"]["matches"]
    assert next(item for item in matches if item["manifest_id"] == manifest)["unit"] == "bpm"


def test_myotest_value_discovery_and_permissions(tmp_path):
    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    manifest = "com.samsung.health.exercise"
    field = "additional_internal.Myotest.effective_contact_time.chart_data.value"
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    matches = invoke_tool(server, "inventory", {"query": "ground contact time"})["data"]["matches"]
    assert any(item["field"] == field and item["unit"] == "ms" for item in matches)
    detail = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
    assert detail["display_name"] == "Ground contact time"
    assert detail["unit"] == "ms" and detail["source_versions"] == [2]
    assert detail["local"]["available"] is None
    assert detail["grouped_analysis_supported"]
    assert detail["measurement_form"]["time_field"] == "duration"
    assert "workout start" in detail["measurement_form"]["grouping_time_basis"]
    assert detail["sql"] == {
        "table": "running_dynamics_points",
        "column": "normalized_value",
        "filter": {"column": "data_type", "value": "effective_contact_time"},
        "raw_column": "value",
        "unit_column": "value_unit",
        "category_column": "score_category",
        "workout_rating_table": "running_dynamics_ratings",
    }
    locked = create_mcp_server(HealthConfig(cache_path=path), allow_records=False)
    detail = invoke_tool(locked, "inventory", {"manifest_id": manifest, "field": field})["data"]
    assert not detail["grouped_analysis_supported"] and "sql" not in detail
    for current, allowed in ((server, True), (locked, False)):
        forms = invoke_tool(current, "inventory", {"manifest_id": manifest})["data"][
            "measurement_forms"
        ]
        form = next(item for item in forms if item["field"] == field)
        assert form["unit"] == "ms" and form["source_versions"] == [2]
        assert form["time_basis"] == "relative" and "workout start" in form["grouping_time_basis"]
        assert form["grouped_analysis_supported"] is allowed
    inactive = field_detail({}, manifest, field, False, False, True, False, False)
    assert not inactive["grouped_analysis_supported"] and "sql" not in inactive


def test_myotest_search_deduplicates_registry_field(tmp_path):
    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    manifest = "com.samsung.health.exercise"
    field = "additional_internal.Myotest.asymmetry.chart_data.value"
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {
                                "path": field.split("."),
                                "descriptions": [{"text": "Published asymmetry"}],
                            }
                        ]
                    }
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    for query in (field, "Published asymmetry"):
        matches = invoke_tool(server, "inventory", {"query": query})["data"]["matches"]
        assert sum(item["field"] == field for item in matches) == 1


def test_myotest_discovery_follows_published_dictionary_shape(tmp_path, monkeypatch):
    from samsung_health_cloud import samsung_field_dictionary as dictionary

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    definition = dictionary.FIELD_DICTIONARY[
        ("com.samsung.health.exercise", dictionary.myotest_field_path("asymmetry"))
    ]
    monkeypatch.setitem(
        dictionary.FIELD_DICTIONARY,
        ("com.samsung.health.exercise", "additional_internal.Other.hidden.chart_data.value"),
        definition,
    )
    monkeypatch.setitem(
        dictionary.FIELD_DICTIONARY,
        ("com.samsung.health.exercise", dictionary.myotest_field_path("new_metric")),
        definition,
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    matches = invoke_tool(server, "inventory", {"query": "new_metric"})["data"]["matches"]
    assert any(item["field"] == dictionary.myotest_field_path("new_metric") for item in matches)
    matches = invoke_tool(server, "inventory", {"query": "Other.hidden"})["data"]["matches"]
    assert not matches
    result = invoke_tool(
        server,
        "inventory",
        {
            "manifest_id": "com.samsung.health.exercise",
            "field": "additional_internal.Other.hidden.chart_data.value",
        },
    )
    assert not result["ok"]

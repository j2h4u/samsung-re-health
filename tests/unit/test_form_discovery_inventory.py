import json
from contextlib import closing

import pytest

from conftest import seed_published_catalog
from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_definitions import field_selection_policy
from samsung_health_cloud.metric_discovery import field_detail
from samsung_health_cloud.metric_forms import FORMS
from samsung_health_cloud.sql_datasets import sql_datasets


@pytest.mark.parametrize(
    "manifest,field,unit",
    [
        ("com.samsung.health.exercise", "live_data.speed", "m/s"),
        ("com.samsung.health.exercise", "live_data.cadence", "count/min"),
        ("com.samsung.health.exercise", "live_data.calorie", "kcal"),
        ("com.samsung.health.exercise", "live_data.percent_of_vo2max", "percent"),
        ("com.samsung.health.exercise", "location_data.altitude", None),
        ("com.samsung.health.heart_rate", "binning_data.heart_rate", "bpm"),
        ("com.samsung.health.hrv", "binning_data.rmssd", "ms"),
        ("com.samsung.health.oxygen_saturation", "binning.spo2", "percent"),
        ("com.samsung.health.skin_temperature", "binning_data.mean", "°C"),
        ("com.samsung.health.respiratory_rate", "binning_data.respiratory_rate", "breaths/min"),
        ("com.samsung.shealth.stress", "binning_data.score", "score"),
    ],
)
def test_nested_units_agree_across_inventory_sql_and_analysis(tmp_path, manifest, field, unit):
    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    detail = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
    forms = invoke_tool(server, "inventory", {"manifest_id": manifest})["data"]["measurement_forms"]
    form = next(item for item in forms if item["field"] == field)
    tables = sql_datasets(cache, path, manifest_id=manifest).values()
    column = next(
        column for table in tables for column in table.columns if column.source_path == field
    )
    result = invoke_tool(
        server,
        "analyze",
        {
            "health_type": manifest,
            "field": field,
            "since": "2024-01-01",
            "until": "2024-01-01",
            "group_by": "day",
        },
    )
    assert result["ok"]
    assert detail["unit"] == form.get("unit") == column.unit == result["data"]["unit"] == unit
    assert detail["unit_status"] == ("known" if unit else "unknown")
    assert (
        column.describe()["unit_status"] == result["data"]["unit_status"] == detail["unit_status"]
    )
    assert FORMS[manifest, field].unit == unit


def test_every_published_numeric_column_has_a_unit_status(tmp_path):
    from samsung_health_cloud.relative_rows import RELATIVE_TABLES
    from samsung_health_cloud.sql_schema import _DOCUMENT_TABLES

    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifests = (
        {name for name, _ in FORMS} | {name for name, _ in RELATIVE_TABLES} | set(_DOCUMENT_TABLES)
    )
    with closing(cache._connect()) as db, db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')", ((name,) for name in manifests)
        )
    for table in sql_datasets(cache, path).values():
        for column in table.columns:
            if column.sql_type in {"INTEGER", "REAL"}:
                description = column.describe()
                assert description["unit_status"] in {"known", "unknown", "not_applicable"}
                if description["unit_status"] == "known":
                    assert description["unit"] is not None
    tables = sql_datasets(cache, path)
    for table, field in (
        ("running_dynamics_points", "score"),
        ("running_dynamics_ratings", "overall_score"),
        ("ecg_samples", "sample_index"),
        ("mood_entries", "mood_type"),
    ):
        column = next(column for column in tables[table].columns if column.name == field)
        assert column.describe()["unit_status"] == "not_applicable"
    for manifest, field in FORMS:
        column = next(
            column
            for table in tables.values()
            if table.manifest_id == manifest
            for column in table.columns
            if column.source_path == field
        )
        detail = field_detail({}, manifest, field, False, False, True, True, False)
        assert (column.unit, column.describe()["unit_status"]) == (
            detail["unit"],
            detail["unit_status"],
        )


def test_nested_registry_unit_is_shared_by_sql_inventory_and_analysis(tmp_path):
    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    manifest = "com.samsung.health.exercise"
    field = "location_data.altitude"
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {
                                "path": field.split("."),
                                "type": "float",
                                "attributes": {"unit": "custom"},
                            }
                        ]
                    }
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    detail = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
    forms = invoke_tool(server, "inventory", {"manifest_id": manifest})["data"]["measurement_forms"]
    form = next(item for item in forms if item["field"] == field)
    result = invoke_tool(
        server,
        "analyze",
        {
            "health_type": manifest,
            "field": field,
            "since": "2024-01-01",
            "until": "2024-01-01",
            "group_by": "day",
        },
    )["data"]
    column = next(
        c
        for table in sql_datasets(HealthCache(path), path).values()
        for c in table.columns
        if c.source_path == field
    )
    assert detail["unit"] == form["unit"] == result["unit"] == column.unit == "custom"
    assert (
        detail["unit_status"]
        == result["unit_status"]
        == column.describe()["unit_status"]
        == "known"
    )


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
        "unit": "bpm",
        "unit_status": "known",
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
    with closing(cache._connect()) as db, db:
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
        "scale_id_column": "score_scale_id",
        "category_code_column": "score_category_code",
        "category_table": "metric_scale_categories",
        "workout_rating_table": "running_dynamics_ratings",
        "workout_rating_scale_id_column": "overall_score_scale_id",
        "workout_rating_category_code_column": "overall_score_category_code",
    }
    overall = invoke_tool(
        server,
        "inventory",
        {
            "manifest_id": manifest,
            "field": "additional_internal.Myotest.effective_contact_time.overall_score",
        },
    )["data"]["sql"]
    assert overall["table"] == "running_dynamics_ratings"
    assert overall["filter"] == {"column": "data_type", "value": "effective_contact_time"}
    assert overall["category_table"] == "metric_scale_categories"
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

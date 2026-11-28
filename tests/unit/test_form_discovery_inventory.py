import json

from conftest import seed_published_catalog

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_discovery import field_selection_policy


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

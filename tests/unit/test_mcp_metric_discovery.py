import json

from conftest import seed_published_catalog

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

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

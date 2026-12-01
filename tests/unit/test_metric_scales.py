import base64
import gzip
import json

import pytest

from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.health_sql import query
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_scales import resolve_ages


def packed(value):
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


@pytest.mark.parametrize(
    "record,expected",
    [
        ({"score": 0, "level_boundary": [1, 10, 20, 30, 40]}, "low"),
        ({"score": 10, "level_boundary": [1, 10, 20, 30, 40]}, "adequate"),
        ({"score": 20, "level_boundary": [1, 10, 20, 30, 40]}, "high"),
        ({"score": 30, "level_boundary": [1, 10, 20, 30, 40]}, "very_high"),
        ({"score": 10, "percent": 25}, "adequate"),
        ({"score": 10, "percent": 50}, "high"),
        ({"score": 10, "percent": 100, "level_boundary": [1, 2]}, "very_high"),
        ({"score": 9, "level_boundary": [1, 10, 20, 30, 40]}, "low"),
        ({"percent": 25}, "adequate"),
        ({"percent": 50, "level_boundary": [1, 2]}, "high"),
        ({"percent": 100}, "very_high"),
    ],
)
def test_ages_cutoffs_and_fallback(record, expected):
    assert resolve_ages(record)[1:3] == (expected, "rated")


@pytest.mark.parametrize(
    "boundary", [[1, 20, 10, 30, 40], [1, 2, None, 4, 5], "not-compressed", packed([1, 2, 3])[:-4]]
)
def test_corrupt_boundaries_do_not_fall_back(boundary):
    assert resolve_ages({"score": 20, "percent": 30, "level_boundary": boundary})[2:] == (
        "invalid",
        None,
    )


def test_scale_join_and_analysis_share_snapshot(tmp_path, monkeypatch):
    import samsung_health_cloud.sql_datasets as datasets_module

    monkeypatch.setattr(datasets_module, "MAX_DOCUMENTS", 3)
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    ages = "com.samsung.health.advanced_glycation_endproduct"
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (ages,))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    ages: {"fields": [{"path": [f], "type": "int"} for f in ("score", "percent")]}
                },
            }
        )
    )
    day = 1704099600000
    records = [
        {
            "datauuid": "one",
            "day_time": day,
            "score": 25,
            "level_boundary": packed([1, 10, 20, 30, 40]),
        },
        {
            "datauuid": "two",
            "day_time": day,
            "score": 25,
            "level_boundary": packed([1, 20, 30, 40, 50]),
        },
        {"datauuid": "three", "day_time": day, "score": 25, "percent": 75},
    ]
    cache.upsert_documents(ages, [{"data": row} for row in records])
    config = HealthConfig(cache_path=path, timezone="UTC")
    server = create_mcp_server(config, allow_records=True)
    detail = invoke_tool(server, "inventory", {"manifest_id": ages, "field": "score"})["data"]
    classification = detail["category_scales"]["records"]["classification"]
    assert classification["score"]["threshold_field"] == "level_boundary"
    assert classification["percent"]["thresholds"] == [25, 50, 75]
    assert detail["sql"]["category_table"] == "metric_scale_categories"
    measurement = "com_samsung_health_advanced_glycation_endproduct_scalars"
    scales = "metric_scale_categories"
    sql = f"SELECT m.score_category, c.category_code, c.label FROM {measurement} m JOIN {scales} c ON m.score_scale_id=c.scale_id AND m.score_category_code=c.category_code ORDER BY m.score_category"
    window = {"since": "2024-01-01", "until": "2024-01-01"}
    for tables in ([measurement, scales], [scales, measurement]):
        result = query(config, sql=sql, tables=tables, **window)
        assert result["rows"] == [
            ["Adequate", "adequate", "Adequate"],
            ["High", "high", "High"],
            ["Very high", "very_high", "Very high"],
        ]
    static = query(
        config,
        sql="SELECT COUNT(*) FROM metric_scale_categories WHERE manifest_id = 'com.samsung.shealth.stress'",
        tables=[scales],
        since="2025-01-01",
        until="2025-01-01",
    )
    assert static["rows"] == [[4]]
    with SamsungHealthLocalClient(config) as client:
        result = client.analyze(ages, field="score", group_by="day", **window)
    distribution = result["buckets"][0]["category_distributions"]["records"]
    assert distribution["rated_count"] == 3
    assert [x["count"] for x in distribution["categories"]] == [0, 1, 1, 1]


@pytest.mark.parametrize("score", [-1, float("nan"), "20"])
def test_bad_score_is_invalid(score):
    assert resolve_ages({"score": score, "level_boundary": [1, 10, 20, 30, 40]})[2] == "invalid"

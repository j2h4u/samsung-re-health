import base64
import gzip
import json
import pathlib
from contextlib import closing

import pytest

from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.health_sql import query
from samsung_health_cloud.mcp_server import SamsungHealthMcpServer, create_mcp_server, invoke_tool
from samsung_health_cloud.metric_scales import resolve_ages


def packed(value: object) -> str:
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
def test_ages_cutoffs_and_fallback(record: dict[str, object], expected: str):
    assert resolve_ages(record)[1:3] == (expected, "rated")


@pytest.mark.parametrize(
    "boundary", [[1, 20, 10, 30, 40], [1, 2, None, 4, 5], "not-compressed", packed([1, 2, 3])[:-4]]
)
def test_corrupt_boundaries_do_not_fall_back(boundary: object):
    assert resolve_ages({"score": 20, "percent": 30, "level_boundary": boundary})[2:] == (
        "invalid",
        None,
    )


def _ages_server(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[HealthConfig, SamsungHealthMcpServer, str]:
    import samsung_health_cloud.sql_datasets as datasets_module

    monkeypatch.setattr(datasets_module, "MAX_DOCUMENTS", 3)
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    ages = "com.samsung.health.advanced_glycation_endproduct"
    with closing(cache._connect()) as db, db:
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
    return config, create_mcp_server(config, allow_records=True), ages


def _assert_ages_inventory(server: SamsungHealthMcpServer, ages: str) -> None:
    detail = invoke_tool(server, "inventory", {"manifest_id": ages, "field": "score"})["data"]
    assert isinstance(detail, dict)
    category_scales = detail["category_scales"]
    assert isinstance(category_scales, dict)
    records_scales = category_scales["records"]
    assert isinstance(records_scales, dict)
    classification = records_scales["classification"]
    assert isinstance(classification, dict)
    score_classification = classification["score"]
    percent_classification = classification["percent"]
    assert isinstance(score_classification, dict) and isinstance(percent_classification, dict)
    assert score_classification["threshold_field"] == "level_boundary"
    assert percent_classification["thresholds"] == [25, 50, 75]
    sql_detail = detail["sql"]
    assert isinstance(sql_detail, dict)
    assert sql_detail["category_table"] == "metric_scale_categories"


def _assert_ages_sql(config: HealthConfig) -> None:
    for tables in (
        ["com_samsung_health_advanced_glycation_endproduct_scalars", "metric_scale_categories"],
        ["metric_scale_categories", "com_samsung_health_advanced_glycation_endproduct_scalars"],
    ):
        result = query(
            config,
            sql=(
                "SELECT m.score_category, c.category_code, c.label "
                "FROM com_samsung_health_advanced_glycation_endproduct_scalars m "
                "JOIN metric_scale_categories c ON m.score_scale_id=c.scale_id "
                "AND m.score_category_code=c.category_code ORDER BY m.score_category"
            ),
            tables=tables,
            since="2024-01-01",
            until="2024-01-01",
        )
        assert result["rows"] == [
            ["Adequate", "adequate", "Adequate"],
            ["High", "high", "High"],
            ["Very high", "very_high", "Very high"],
        ]
    static = query(
        config,
        sql="SELECT COUNT(*) FROM metric_scale_categories WHERE manifest_id = 'com.samsung.shealth.stress'",
        tables=["metric_scale_categories"],
        since="2025-01-01",
        until="2025-01-01",
    )
    assert static["rows"] == [[4]]


def test_scale_join_and_analysis_share_snapshot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    config, server, ages = _ages_server(tmp_path, monkeypatch)
    _assert_ages_inventory(server, ages)
    _assert_ages_sql(config)
    with SamsungHealthLocalClient(config) as client:
        result = client.analyze(
            ages,
            field="score",
            group_by="day",
            since="2024-01-01",
            until="2024-01-01",
        )
    buckets = result["buckets"]
    assert isinstance(buckets, list) and isinstance(buckets[0], dict)
    distributions = buckets[0]["category_distributions"]
    assert isinstance(distributions, dict)
    distribution = distributions["records"]
    assert isinstance(distribution, dict)
    assert distribution["rated_count"] == 3
    assert [x["count"] for x in distribution["categories"]] == [0, 1, 1, 1]


@pytest.mark.parametrize("score", [-1, float("nan"), "20"])
def test_bad_score_is_invalid(score: object):
    assert resolve_ages({"score": score, "level_boundary": [1, 10, 20, 30, 40]})[2] == "invalid"


def test_registered_scales_discover_and_join_by_source_code(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    from samsung_health_cloud.samsung_field_dictionary import CATEGORY_SCALES, CategoryScale

    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.health.ecg"
    field = "synthetic_code"
    monkeypatch.setitem(
        CATEGORY_SCALES,
        (manifest, field),
        CategoryScale("synthetic", 3, {3: "same", 4: "same"}, "test evidence"),
    )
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
                            {"path": [field], "type": "int"},
                            {"path": ["classification"], "type": "int"},
                        ]
                    }
                },
            }
        )
    )
    cache.upsert_documents(
        manifest,
        [{"data": {"datauuid": "one", "start_time": 1704099600000, field: 4, "classification": 6}}],
    )
    config = HealthConfig(cache_path=path, timezone="UTC")
    server = create_mcp_server(config, allow_records=True)
    detail = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
    assert isinstance(detail, dict)
    sql_detail = detail["sql"]
    assert isinstance(sql_detail, dict)
    table = sql_detail["table"]
    assert table == "com_samsung_health_ecg_scalars"
    assert sql_detail["category_code_column"] == field + "_category_code"
    sql = (
        "SELECT m.synthetic_code, c.category_code, c.label, c.lower_bound "
        "FROM com_samsung_health_ecg_scalars m "
        "JOIN metric_scale_categories c ON m.synthetic_code_scale_id = c.scale_id "
        "AND m.synthetic_code_category_code = c.category_code"
    )
    result = query(
        config,
        sql=sql,
        tables=[table, "metric_scale_categories"],
        since="2024-01-01",
        until="2024-01-01",
    )
    assert result["rows"] == [[4, "4", "same", None]]
    result = query(
        config,
        sql="SELECT scale_id, category_code, COUNT(*) FROM metric_scale_categories GROUP BY scale_id, category_code HAVING COUNT(*) > 1",
        tables=["metric_scale_categories"],
        since="2024-01-01",
        until="2024-01-01",
    )
    assert result["rows"] == []


def test_catalog_codes_versions_and_field_identity():
    from dataclasses import replace

    from samsung_health_cloud.metric_forms import EXERCISE, VITALS
    from samsung_health_cloud.samsung_field_dictionary import (
        MYOTEST_OVERALL,
        MYOTEST_SCORE,
        CategoryScale,
        ScoreCategoryScale,
    )
    from samsung_health_cloud.scale_catalog import catalog_rows, category_values, scale_id, scales

    registry = scales()
    point = (EXERCISE, MYOTEST_SCORE)
    overall = (EXERCISE, MYOTEST_OVERALL)
    definition = registry[point]
    assert isinstance(definition, (CategoryScale, ScoreCategoryScale))
    overall_definition = registry[overall]
    assert isinstance(overall_definition, (CategoryScale, ScoreCategoryScale))
    assert category_values(point, definition, 2, 2)[1::2] == ("rated", "2")
    assert category_values(point, definition, 2, 1)[1::2] == ("unknown", None)
    assert category_values(point, definition, 3, 2)[1::2] == ("invalid", None)
    assert category_values(point, definition, None, 2)[1::2] == ("missing", None)
    assert scale_id(point, definition) != scale_id(overall, overall_definition)
    assert scale_id(point, definition) == scale_id(
        point, replace(definition, evidence="new", colors={0: "red", 1: "red", 2: "red"})
    )
    vitals_ids = {scale_id(key, scale) for key, scale in registry.items() if key[0] == VITALS}
    assert len(vitals_ids) == 5
    rows = list(catalog_rows())
    assert all(row[-1] == 2 for row in rows if row[1:3] == point)

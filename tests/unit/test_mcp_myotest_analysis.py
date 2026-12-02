import base64
import gzip
import json
import pathlib
from contextlib import closing
from datetime import datetime
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import SamsungHealthMcpServer, create_mcp_server, invoke_tool

EXERCISE = "com.samsung.health.exercise"
FIELD = "additional_internal.Myotest.asymmetry.chart_data.value"


class Distribution(TypedDict):
    rated_count: int
    total_count: int
    missing_count: int
    unknown_count: int
    invalid_count: int
    categories: list[dict[str, object]]


class Bucket(TypedDict):
    start: str
    end_exclusive: str
    total_count: int
    count: int
    mean: float | None
    min: float | None
    max: float | None
    category_distributions: dict[str, Distribution]


class Analysis(TypedDict):
    unit: str | None
    unit_status: str
    unreadable_records: int
    buckets: list[Bucket]
    category_scales: dict[str, object]


def packed(
    version: int,
    values: list[float],
    scores: list[int | None] | None = None,
    overall: int | None = None,
) -> str:
    payload = {
        "data": [
            {
                "service_name": "Myotest",
                "version": version,
                "advanced_metrics": [
                    {
                        "data_type": "asymmetry",
                        "overall_score": overall,
                        "chart_data": [
                            {"duration": 100, "value": value, "score": score}
                            for value, score in zip(
                                values, scores or [None] * len(values), strict=True
                            )
                        ],
                    }
                ],
            }
        ]
    }
    return base64.b64encode(gzip.compress(json.dumps(payload).encode())).decode()


def stamp(text: str) -> int:
    return int(
        datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Europe/Paris")).timestamp() * 1000
    )


@pytest.fixture
def setup(tmp_path: pathlib.Path) -> tuple[HealthConfig, SamsungHealthMcpServer]:
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (EXERCISE,))
    records = [
        ("2024-12-30T23:55:00", packed(2, [-0.125, 0.125, 0], [0, 1, 3], overall=2)),
        ("2024-12-31T09:00:00", packed(3, [0.1], [2], overall=1)),
        ("2024-12-31T10:00:00", "broken"),
        ("2025-01-01T00:00:00", packed(2, [0.2])),
    ]
    cache.upsert_documents(
        EXERCISE,
        [
            {
                "data": {
                    "datauuid": str(i),
                    "start_time": stamp(day),
                    "end_time": stamp(day) + 600_000,
                    "additional_internal": payload,
                }
            }
            for i, (day, payload) in enumerate(records)
        ],
    )
    config = HealthConfig(cache_path=path, timezone="Europe/Paris")
    return config, create_mcp_server(config, allow_records=True)


@pytest.mark.parametrize("group_by", ["day", "week", "month", "year"])
def test_analysis_matches_sql_for_each_bucket(
    setup: tuple[HealthConfig, SamsungHealthMcpServer], group_by: str
):
    _, server = setup
    args: dict[str, object] = {
        "health_type": EXERCISE,
        "field": FIELD,
        "since": "2024-12-30",
        "until": "2025-01-02",
        "group_by": group_by,
    }
    result = invoke_tool(server, "analyze", args)
    assert result["ok"], result
    data = cast(Analysis, result["data"])
    assert data["unit"] == "%"
    assert data["unit_status"] == "known"
    assert data["unreadable_records"] == 1
    full = invoke_tool(
        server,
        "query",
        {
            "sql": "SELECT COUNT(*) FROM running_dynamics_points",
            "tables": ["running_dynamics_points"],
            "since": args["since"],
            "until": args["until"],
        },
    )
    assert full["ok"], full
    assert (
        cast(dict[str, int], cast(dict[str, object], full["data"])["unreadable_records"])[
            "running_dynamics_points"
        ]
        == data["unreadable_records"]
    )
    for bucket in data["buckets"]:
        start = max(
            stamp("2024-12-30T00:00:00"),
            int(datetime.fromisoformat(bucket["start"]).timestamp() * 1000),
        )
        end = min(
            stamp("2025-01-02T23:59:59.999"),
            int(datetime.fromisoformat(bucket["end_exclusive"]).timestamp() * 1000) - 1,
        )
        sql = invoke_tool(
            server,
            "query",
            {
                "sql": "SELECT COUNT(*), COUNT(normalized_value), AVG(normalized_value), MIN(normalized_value), MAX(normalized_value) FROM running_dynamics_points WHERE data_type = 'asymmetry'",
                "tables": ["running_dynamics_points"],
                "since": datetime.fromtimestamp(start / 1000, ZoneInfo("Europe/Paris")).isoformat(),
                "until": datetime.fromtimestamp(end / 1000, ZoneInfo("Europe/Paris")).isoformat(),
            },
        )
        assert sql["ok"], sql
        assert cast(list[object], cast(dict[str, object], sql["data"])["rows"])[0] == [
            cast(dict[str, object], bucket)[k]
            for k in ("total_count", "count", "mean", "min", "max")
        ]
    if group_by == "day":
        assert [(b["total_count"], b["count"], b["mean"]) for b in data["buckets"]] == [
            (3, 2, 0),
            (1, 0, None),
            (1, 1, 20),
            (0, 0, None),
        ]
        first = data["buckets"][0]["category_distributions"]
        assert first["points"] == {
            "rated_count": 2,
            "total_count": 3,
            "missing_count": 0,
            "unknown_count": 0,
            "invalid_count": 1,
            "categories": [
                {"label": "Improve", "count": 1, "share": 0.5},
                {"label": "Good", "count": 1, "share": 0.5},
                {"label": "Great", "count": 0, "share": 0},
            ],
        }
        assert first["workouts"]["categories"][2] == {"label": "Great", "count": 1, "share": 1}
        assert first["workouts"]["total_count"] == 1
        second = data["buckets"][1]["category_distributions"]
        assert second["points"]["unknown_count"] == second["workouts"]["unknown_count"] == 1
        assert second["points"]["categories"][2]["share"] is None
        third = data["buckets"][2]["category_distributions"]
        assert third["points"]["missing_count"] == third["workouts"]["missing_count"] == 1


def test_sql_keeps_vendor_workout_ratings_separate(
    setup: tuple[HealthConfig, SamsungHealthMcpServer],
):
    _, server = setup
    result = invoke_tool(
        server,
        "query",
        {
            "sql": "SELECT source_version, overall_score, overall_category, overall_status "
            "FROM running_dynamics_ratings ORDER BY session_start_ms",
            "tables": ["running_dynamics_ratings"],
            "since": "2024-12-30",
            "until": "2025-01-02",
        },
    )
    assert result["ok"], result
    assert cast(dict[str, object], result["data"])["rows"] == [
        [2, 2, "Great", "rated"],
        [3, 1, None, "unknown"],
        [2, None, None, "missing"],
    ]
    analysis = invoke_tool(
        server,
        "analyze",
        {
            "health_type": EXERCISE,
            "field": "additional_internal.Myotest.asymmetry.overall_score",
            "since": "2024-12-30",
            "until": "2025-01-02",
            "group_by": "week",
        },
    )
    assert analysis["ok"], analysis
    bucket = cast(Analysis, analysis["data"])["buckets"][0]
    assert "mean" not in bucket
    assert set(bucket["category_distributions"]) == {"workouts"}
    assert bucket["category_distributions"]["workouts"]["rated_count"] == 1


def test_activity_level_uses_the_same_category_contract_without_a_numeric_average(
    tmp_path: pathlib.Path,
):
    manifest = "com.samsung.shealth.activity_level"
    table = "com_samsung_shealth_activity_level_scalars"
    path = tmp_path / "activity.sqlite3"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    instant = stamp("2024-12-30T10:00:00")
    cache.upsert_documents(
        manifest,
        [
            {"data": {"datauuid": str(i), "start_time": instant + i, "activity_level": code}}
            for i, code in enumerate((180002, 180004, 0, None))
        ],
    )
    server = create_mcp_server(
        HealthConfig(cache_path=path, timezone="Europe/Paris"), allow_records=True
    )
    field = "activity_level"
    window = {"since": "2024-12-30", "until": "2024-12-30"}
    inventory = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})
    assert inventory["ok"], inventory
    analysis = invoke_tool(
        server, "analyze", {"health_type": manifest, "field": field, "group_by": "day", **window}
    )
    assert analysis["ok"], analysis
    data = cast(Analysis, analysis["data"])
    assert data["category_scales"] == cast(dict[str, object], inventory["data"])["category_scales"]
    bucket = data["buckets"][0]
    assert "mean" not in bucket
    distribution = bucket["category_distributions"]["records"]
    assert distribution["total_count"] == 4
    assert distribution["rated_count"] == 2
    assert distribution["missing_count"] == distribution["unknown_count"] == 1
    assert distribution["categories"][0] == {"label": "sedentary", "count": 1, "share": 0.5}
    result = invoke_tool(
        server,
        "query",
        {
            "sql": "SELECT activity_level, activity_level_category, activity_level_status "
            "FROM com_samsung_shealth_activity_level_scalars ORDER BY time_ms",
            "tables": [table],
            **window,
        },
    )
    assert result["ok"], result
    assert cast(dict[str, object], result["data"])["rows"] == [
        [180002, "sedentary", "rated"],
        [180004, "active", "rated"],
        [0, None, "unknown"],
        [None, None, "missing"],
    ]


def test_permission_and_budget_fail_without_partial_data(
    setup: tuple[HealthConfig, SamsungHealthMcpServer], monkeypatch: pytest.MonkeyPatch
):
    import samsung_health_cloud.myotest_analysis as analysis

    config, server = setup
    args: dict[str, object] = {
        "health_type": EXERCISE,
        "field": FIELD,
        "since": "2024-12-30",
        "until": "2025-01-02",
        "group_by": "day",
    }
    denied = invoke_tool(create_mcp_server(config), "analyze", args)
    assert not denied["ok"] and "data" not in denied
    monkeypatch.setattr(analysis, "MAX_DOCUMENTS", 1)
    limited = invoke_tool(server, "analyze", args)
    assert not limited["ok"] and "data" not in limited
    monkeypatch.setattr(analysis, "MAX_DOCUMENTS", 50_000)
    monkeypatch.setattr(analysis, "MAX_ROWS", 1)
    limited = invoke_tool(server, "analyze", args)
    assert not limited["ok"] and "data" not in limited


def test_window_unreadable_count_does_not_depend_on_metric(
    setup: tuple[HealthConfig, SamsungHealthMcpServer],
):
    _, server = setup
    result = invoke_tool(
        server,
        "analyze",
        {
            "health_type": EXERCISE,
            "field": "additional_internal.Myotest.effective_contact_time.chart_data.value",
            "since": "2024-12-30",
            "until": "2025-01-02",
            "group_by": "day",
        },
    )
    assert result["ok"], result
    data = cast(Analysis, result["data"])
    assert data["unreadable_records"] == 1
    assert all(b["total_count"] == b["count"] == 0 for b in data["buckets"])

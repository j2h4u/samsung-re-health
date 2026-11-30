import base64
import gzip
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

EXERCISE = "com.samsung.health.exercise"
FIELD = "additional_internal.Myotest.asymmetry.chart_data.value"


def packed(version, values, scores=None):
    payload = {
        "data": [
            {
                "service_name": "Myotest",
                "version": version,
                "advanced_metrics": [
                    {
                        "data_type": "asymmetry",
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


def stamp(text):
    return int(
        datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Europe/Paris")).timestamp() * 1000
    )


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (EXERCISE,))
    records = [
        ("2024-12-30T23:55:00", packed(2, [-0.125, 0.125, 0], [0, 1, 3])),
        ("2024-12-31T09:00:00", packed(3, [0.1])),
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
def test_analysis_matches_sql_for_each_bucket(setup, group_by):
    _, server = setup
    args = {
        "health_type": EXERCISE,
        "field": FIELD,
        "since": "2024-12-30",
        "until": "2025-01-02",
        "group_by": group_by,
    }
    result = invoke_tool(server, "analyze", args)
    assert result["ok"], result
    data = result["data"]
    assert data["unit"] == "%"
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
        full["data"]["unreadable_records"]["running_dynamics_points"] == data["unreadable_records"]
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
        assert sql["data"]["rows"][0] == [
            bucket[k] for k in ("total_count", "count", "mean", "min", "max")
        ]
    if group_by == "day":
        assert [(b["total_count"], b["count"], b["mean"]) for b in data["buckets"]] == [
            (3, 2, 0),
            (1, 0, None),
            (1, 1, 20),
            (0, 0, None),
        ]


def test_permission_and_budget_fail_without_partial_data(setup, monkeypatch):
    import samsung_health_cloud.myotest_analysis as analysis

    config, server = setup
    args = {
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


def test_window_unreadable_count_does_not_depend_on_metric(setup):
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
    assert result["data"]["unreadable_records"] == 1
    assert all(b["total_count"] == b["count"] == 0 for b in result["data"]["buckets"])

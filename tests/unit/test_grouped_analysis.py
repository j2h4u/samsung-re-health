import pathlib
from contextlib import closing
from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud.exceptions import UsageError
from samsung_health_cloud.grouped_analysis import grouped_analysis


def obj(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def items(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [obj(item) for item in cast(list[object], value)]


def ms(value: str) -> int:
    return int(
        datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Europe/Paris")).timestamp() * 1000
    )


def test_calendar_buckets_and_inclusive_bounds():
    data = [
        (ms("2024-01-01T00:00:00"), 2),
        (ms("2024-01-03T23:59:59"), 6),
        (ms("2024-01-04T00:00:00"), 100),
    ]
    buckets = grouped_analysis(
        data,
        since_ms=ms("2024-01-01T00:00:00"),
        until_ms=ms("2024-01-03T23:59:59"),
        group_by="day",
        timezone="Europe/Paris",
    )
    assert [(b["count"], b["mean"], b["min"], b["max"]) for b in buckets] == [
        (1, 2, 2, 2),
        (0, None, None, None),
        (1, 6, 6, 6),
    ]
    assert buckets[0]["start"] == "2024-01-01T00:00:00+01:00"


@pytest.mark.parametrize("group_by,expected", [("week", 3), ("month", 2)])
def test_historical_calendar_alignment(group_by: str, expected: int):
    buckets = grouped_analysis(
        [],
        since_ms=ms("2024-01-28T00:00:00"),
        until_ms=ms("2024-02-06T00:00:00"),
        group_by=group_by,
        timezone="Europe/Paris",
    )
    assert len(buckets) == expected
    assert all(b["count"] == 0 for b in buckets)


def test_cap_before_consuming_measurements() -> None:
    with pytest.raises(UsageError, match="larger group_by or narrower range"):
        grouped_analysis(
            iter(lambda: pytest.fail("must not read records"), None),
            since_ms=ms("2024-01-01T00:00:00"),
            until_ms=ms("2024-05-01T00:00:00"),
            group_by="day",
            timezone="Europe/Paris",
        )


def test_year_buckets_use_local_january_first():
    buckets = grouped_analysis(
        [(ms("2024-12-31T23:59:59"), 8), (ms("2025-01-01T00:00:00"), 10)],
        since_ms=ms("2024-12-31T23:00:00"),
        until_ms=ms("2025-01-01T00:00:00"),
        group_by="year",
        timezone="Europe/Paris",
    )
    assert [(b["start"], b["mean"]) for b in buckets] == [
        ("2024-01-01T00:00:00+01:00", 8),
        ("2025-01-01T00:00:00+01:00", 10),
    ]


def test_mcp_grouped_scalar_and_invalid_field(tmp_path: pathlib.Path):
    from conftest import seed_published_catalog
    from samsung_health_cloud import HealthConfig
    from samsung_health_cloud.cache import HealthCache
    from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    cache = HealthCache(path)
    cache.upsert_documents(
        "com.samsung.health.weight",
        [
            {"data": {"datauuid": "w1", "start_time": ms("2024-01-01T12:00:00"), "weight": 70.0}},
            {"data": {"datauuid": "w2", "start_time": ms("2024-01-03T23:59:59"), "weight": 74.0}},
        ],
    )
    config = HealthConfig(cache_path=path, timezone="Europe/Paris")
    server = create_mcp_server(config=config, allow_records=True)
    args: dict[str, object] = {
        "health_type": "weight",
        "field": "weight",
        "since": "2024-01-01",
        "until": "2024-01-03",
        "group_by": "day",
    }
    result = invoke_tool(server, "analyze", args)
    assert result["ok"] is True
    assert obj(result["data"])["unit"] == "kg"
    assert [bucket["mean"] for bucket in items(obj(result["data"])["buckets"])] == [70, None, 74]
    assert invoke_tool(server, "analyze", {**args, "field": "datauuid"})["ok"] is False
    assert invoke_tool(server, "analyze", {**args, "period": "week"})["ok"] is False
    assert invoke_tool(create_mcp_server(config=config), "analyze", args)["ok"] is False


def test_grouped_nested_analysis_reports_unreadable_records(tmp_path: pathlib.Path):
    import base64
    import gzip
    import json

    from conftest import seed_published_catalog
    from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
    from samsung_health_cloud.cache import HealthCache

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    stamp = ms("2024-01-01T12:00:00")
    payload = base64.b64encode(
        gzip.compress(json.dumps([{"start_time": stamp, "heart_rate": 72}]).encode())
    ).decode()
    values = [None, "bad", "[]", payload, "{}", "H4sIAAAA"]
    cache = HealthCache(path)
    cache.upsert_documents(
        "com.samsung.health.heart_rate",
        [
            {
                "data": {
                    "datauuid": str(i),
                    "start_time": stamp,
                    **({"binning_data": value} if value is not None else {}),
                }
            }
            for i, value in enumerate(values)
        ],
    )
    with SamsungHealthLocalClient(HealthConfig(cache_path=path, timezone="Europe/Paris")) as client:
        result = client.analyze(
            "heart_rate",
            field="binning_data.heart_rate",
            since="2024-01-01",
            until="2024-01-01",
            group_by="day",
        )
    assert result["unreadable_records"] == 3
    assert result["unit"] == "bpm"
    assert [(b["count"], b["mean"]) for b in items(result["buckets"])] == [(1, 72)]


@pytest.mark.parametrize("group_by", ["day", "week", "month", "year"])
@pytest.mark.parametrize(
    "manifest,field,hour",
    [
        ("com.samsung.shealth.step_daily_trend", "count", 0),
        ("com.samsung.health.advanced_glycation_endproduct", "score", 9),
    ],
)
def test_mcp_daily_dates_in_negative_offset(
    tmp_path: pathlib.Path, group_by: str, manifest: str, field: str, hour: int
):
    import json
    from datetime import UTC

    from conftest import seed_published_catalog
    from samsung_health_cloud import HealthConfig
    from samsung_health_cloud.cache import HealthCache
    from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    cache = HealthCache(path)
    if "advanced_glycation" in manifest:
        with closing(cache._connect()) as db, db:
            db.execute("INSERT INTO manifests VALUES (?, ?, ?, ?)", (manifest, 1, 1, ""))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {"path": [field], "type": "int", "attributes": {"unit": "count"}}
                        ]
                    }
                },
            }
        )
    )
    stamp = int(datetime(2024, 1, 1, hour, tzinfo=UTC).timestamp() * 1000)
    cache.upsert_documents(manifest, [{"data": {"day_time": stamp, field: 42}}])
    server = create_mcp_server(
        HealthConfig(cache_path=path, timezone="America/Los_Angeles"), allow_records=True
    )
    result = invoke_tool(
        server,
        "analyze",
        {
            "health_type": manifest,
            "field": field,
            "since": "2024-01-01T12:00:00",
            "until": "2024-01-01T13:00:00",
            "group_by": group_by,
        },
    )
    assert result["ok"], result
    assert [bucket["mean"] for bucket in items(obj(result["data"])["buckets"])] == [42]


def test_alert_points_outside_parent_are_analyzed(tmp_path: pathlib.Path):
    import base64
    import gzip
    import json

    from conftest import seed_published_catalog
    from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
    from samsung_health_cloud.cache import HealthCache

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    manifest = "com.samsung.shealth.alerted_heart_rate"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    parent = ms("2024-01-01T12:00:00")
    point = ms("2024-01-03T12:00:00")
    payload = base64.b64encode(
        gzip.compress(json.dumps([{"start_time": point, "heart_rate": 72}]).encode())
    ).decode()
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "alert",
                    "start_time": parent,
                    "end_time": parent + 1,
                    "binning_data": payload,
                }
            }
        ],
    )
    with SamsungHealthLocalClient(HealthConfig(cache_path=path, timezone="Europe/Paris")) as client:
        result = client.analyze(
            manifest,
            field="binning_data.heart_rate",
            since="2024-01-03",
            until="2024-01-03",
            group_by="day",
        )
    assert result["unit"] == "bpm"
    assert [(b["count"], b["mean"]) for b in items(result["buckets"])] == [(1, 72)]


def test_calories_grouped_preserves_zero_on_samsung_date(tmp_path: pathlib.Path):
    import json

    from conftest import seed_published_catalog
    from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
    from samsung_health_cloud.cache import HealthCache

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    manifest = "com.samsung.shealth.calories_burned"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry" / "registry.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {manifest: {"fields": [{"path": ["active_calorie"], "type": "float"}]}},
            }
        )
    )
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "c",
                    "day_time": 1704067200000,
                    "active_calorie": 0,
                    "total_exercise_calories": 0,
                }
            }
        ],
    )
    with SamsungHealthLocalClient(HealthConfig(cache_path=path, timezone="Europe/Paris")) as client:
        result = client.analyze(
            manifest, field="active_calorie", since="2024-01-01", until="2024-01-01", group_by="day"
        )
        exercise = client.analyze(
            manifest,
            field="total_exercise_calories",
            since="2024-01-01",
            until="2024-01-01",
            group_by="day",
        )
    assert result["unit"] == "kcal"
    assert [(b["count"], b["mean"]) for b in items(result["buckets"])] == [(1, 0)]
    assert exercise["unit"] == "kcal"
    assert [(b["count"], b["mean"]) for b in items(exercise["buckets"])] == [(1, 0)]

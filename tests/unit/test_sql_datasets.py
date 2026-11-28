import base64
import gzip
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.exceptions import SamsungHealthCloudError
from samsung_health_cloud.metric_forms import EXERCISE, STRESS
from samsung_health_cloud.sql_datasets import dataset_rows, sql_datasets


def packed(value):
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def setup_cache(tmp_path):
    path = tmp_path / "cache.sqlite"
    cache = HealthCache(path)
    daily = "com.samsung.shealth.vitality_score"
    with cache._connect() as db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')", [(STRESS,), (EXERCISE,), (daily,)]
        )
    registry = path.parent / "metric-registry" / "registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    daily: {
                        "fields": [
                            {"path": ["total_score"], "type": "integer"},
                            {"path": ["account_id"], "type": "integer"},
                            {"path": ["score_text"], "type": "string"},
                        ]
                    }
                },
            }
        )
    )
    return cache, path, daily


def test_catalog_and_grouped_points(tmp_path):
    cache, path, daily = setup_cache(tmp_path)
    t = 1704067200000
    cache.upsert_documents(
        STRESS,
        [
            {
                "data": {
                    "datauuid": "private",
                    "start_time": t,
                    "end_time": t + 10,
                    "binning_data": packed(
                        [
                            {"start_time": t, "end_time": t + 2, "score": 12},
                            {"start_time": t, "score_max": 20},
                            {"start_time": t + 100, "score": 4},
                        ]
                    ),
                }
            }
        ],
    )
    cache.upsert_documents(
        EXERCISE,
        [
            {
                "data": {
                    "datauuid": "workout",
                    "start_time": t,
                    "live_data": packed(
                        [{"start_time": t, "percent_of_vo2max": 62, "heart_rate": 100}]
                    ),
                }
            }
        ],
    )
    datasets = sql_datasets(cache, path)
    scalar = next(ds for ds in datasets.values() if ds.manifest_id == daily)
    assert [c.name for c in scalar.columns] == ["record_id", "day", "total_score"]
    selected = (datasets["stress_points"], datasets["exercise_points"])
    with dataset_rows(
        cache,
        selected,
        since_ms=t,
        until_ms=t + 10,
        timezone=ZoneInfo("UTC"),
        deadline=time.monotonic() + 5,
        unreadable={},
    ) as rows:
        stress = [
            dict(zip((c.name for c in selected[0].columns), row, strict=True))
            for row in rows["stress_points"]
        ]
        exercise = [
            dict(zip((c.name for c in selected[1].columns), row, strict=True))
            for row in rows["exercise_points"]
        ]
    assert len(stress) == 2
    assert stress[0]["point_index"] == 0 and stress[1]["point_index"] == 1
    assert stress[0]["score"] == 12 and stress[0]["score_max"] is None
    assert stress[1]["score"] is None and stress[1]["score_max"] == 20
    assert stress[0]["end_time_ms"] == t + 2 and stress[1]["end_time_ms"] is None
    assert "private" not in str(stress)
    assert exercise[0]["percent_of_vo2max"] == 62
    assert exercise[0]["workout_id"] == exercise[0]["record_id"]


def test_daily_uses_calendar_dates_in_negative_zone_and_readonly_snapshot(tmp_path):
    cache, path, daily = setup_cache(tmp_path)
    day = 1704067200000
    cache.upsert_documents(daily, [{"data": {"datauuid": "a", "day_time": day, "total_score": 80}}])
    dataset = next(ds for ds in sql_datasets(cache, path).values() if ds.manifest_id == daily)
    tz = ZoneInfo("America/Los_Angeles")
    start = int(datetime(2024, 1, 1, tzinfo=tz).timestamp() * 1000)
    with dataset_rows(
        cache,
        (dataset,),
        since_ms=start,
        until_ms=start + 86_399_999,
        timezone=tz,
        deadline=time.monotonic() + 5,
        unreadable={},
    ) as rows:
        cache.upsert_documents(
            daily, [{"data": {"datauuid": "b", "day_time": day, "total_score": 90}}]
        )
        assert [row[1:] for row in rows[dataset.name]] == [("2024-01-01", 80)]


def test_unreadable_and_budget(tmp_path, monkeypatch):
    cache, path, _ = setup_cache(tmp_path)
    t = 1704067200000
    cache.upsert_documents(STRESS, [{"data": {"start_time": t, "binning_data": "bad"}}])
    dataset = sql_datasets(cache, path)["stress_points"]
    errors = {}
    with dataset_rows(
        cache,
        (dataset,),
        since_ms=t,
        until_ms=t,
        timezone=ZoneInfo("UTC"),
        deadline=time.monotonic() + 5,
        unreadable=errors,
    ) as rows:
        assert list(rows[dataset.name]) == []
    assert errors == {"stress_points": 1}
    monkeypatch.setattr("samsung_health_cloud.sql_datasets.MAX_BYTES", 1)
    with (
        pytest.raises(SamsungHealthCloudError, match="budget"),
        dataset_rows(
            cache,
            (dataset,),
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ) as rows,
    ):
        list(rows[dataset.name])


def test_sleep_and_movement_intervals_overlap_and_preserve_types(tmp_path):
    cache, path, _ = setup_cache(tmp_path)
    sleep = "com.samsung.health.sleep"
    stage = "com.samsung.health.sleep_stage"
    movement = "com.samsung.health.movement"
    t = 1704067200000
    with cache._connect() as db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')", [(sleep,), (stage,), (movement,)]
        )
    cache.upsert_documents(
        sleep, [{"data": {"datauuid": "secret-sleep", "start_time": t, "end_time": t + 20}}]
    )
    cache.upsert_documents(
        stage,
        [
            {
                "data": {
                    "datauuid": "stage",
                    "sleep_id": "secret-sleep",
                    "start_time": t + 1,
                    "end_time": t + 11,
                    "stage": 40003,
                }
            }
        ],
    )
    cache.upsert_documents(
        movement,
        [
            {
                "data": {
                    "datauuid": "movement",
                    "start_time": t,
                    "end_time": t + 30,
                    "binning_data": packed(
                        [
                            {"start_time": t, "end_time": t + 10, "activity_level": 1.5},
                            {"start_time": t + 11, "end_time": t + 19, "activity_level": 2.5},
                            {"start_time": t + 21, "end_time": t + 30, "activity_level": 3.5},
                        ]
                    ),
                }
            }
        ],
    )
    datasets = sql_datasets(cache, path)
    selected = tuple(
        datasets[name]
        for name in (
            "com_samsung_health_sleep_intervals",
            "com_samsung_health_sleep_stage_intervals",
            "com_samsung_health_movement_binning_data_points_start_time",
        )
    )
    with dataset_rows(
        cache,
        selected,
        since_ms=t + 10,
        until_ms=t + 20,
        timezone=ZoneInfo("UTC"),
        deadline=time.monotonic() + 5,
        unreadable={},
    ) as rows:
        result = [
            [dict(zip((c.name for c in ds.columns), row, strict=True)) for row in rows[ds.name]]
            for ds in selected
        ]
    assert result[0][0]["duration_ms"] == 20
    assert result[0][0]["sleep_id"] == result[1][0]["sleep_id"]
    assert result[1][0]["duration_ms"] == 10
    assert result[1][0]["stage"] == 40003
    assert selected[1].columns[-1].describe()["enum"][40003] == "deep"
    assert "secret-sleep" not in str(result)
    assert [row["activity_level"] for row in result[2]] == [1.5, 2.5]
    assert result[2][0]["end_time_ms"] == t + 10


def test_explicit_enum_is_a_typed_scalar(tmp_path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.health.antioxidant"
    t = 1704067200000
    with cache._connect() as db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry" / "registry.json"
    data = json.loads(registry.read_text())
    data["schemas"][manifest] = {"fields": [{"path": ["level"], "type": "int"}]}
    registry.write_text(json.dumps(data))
    cache.upsert_documents(manifest, [{"data": {"datauuid": "a", "start_time": t, "level": 2}}])
    dataset = sql_datasets(cache, path)["com_samsung_health_antioxidant_scalars"]
    assert dataset.columns[-1].name == "level"
    assert dataset.columns[-1].sql_type == "INTEGER"
    assert dataset.columns[-1].describe()["enum"][2] == "adequate"
    with dataset_rows(
        cache,
        (dataset,),
        since_ms=t,
        until_ms=t,
        timezone=ZoneInfo("UTC"),
        deadline=time.monotonic() + 5,
        unreadable={},
    ) as rows:
        assert list(rows[dataset.name])[0][-1] == 2


def test_sql_only_fields_and_stress_event_interval(tmp_path):
    cache, path, _ = setup_cache(tmp_path)
    activity = "com.samsung.shealth.activity_level"
    zone = "com.samsung.shealth.exercise.hr_zone"
    stress = "com.samsung.shealth.alerted_stress"
    t = 1704067200000
    with cache._connect() as db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')", [(activity,), (zone,), (stress,)]
        )
    registry = path.parent / "metric-registry" / "registry.json"
    data = json.loads(registry.read_text())
    data["schemas"][activity] = {"fields": [{"path": ["activity_level"], "type": "int"}]}
    data["schemas"][zone] = {
        "fields": [
            {"path": [name], "type": "int"}
            for name in ("max_hr_custom", "max_hr_auto", "at", "ant", "control_status")
        ]
    }
    registry.write_text(json.dumps(data))
    cache.upsert_documents(
        activity, [{"data": {"datauuid": "a", "start_time": t, "activity_level": 180004}}]
    )
    cache.upsert_documents(
        zone, [{"data": {"datauuid": "b", "start_time": t, "max_hr_auto": 190, "at": 150}}]
    )
    cache.upsert_documents(
        stress, [{"data": {"datauuid": "c", "start_time": t, "end_time": t + 20}}]
    )
    datasets = sql_datasets(cache, path)
    selected = tuple(
        datasets[name]
        for name in (
            "com_samsung_shealth_activity_level_scalars",
            "com_samsung_shealth_exercise_hr_zone_scalars",
            "com_samsung_shealth_alerted_stress_intervals",
        )
    )
    assert {c.name for c in selected[1].columns} == {
        "record_id",
        "time_ms",
        "day",
        "max_hr_custom",
        "max_hr_auto",
        "at",
        "ant",
    }
    assert selected[0].columns[-1].describe()["enum"][180004] == "active"
    assert "sleep_id" not in {c.name for c in selected[2].columns}
    with dataset_rows(
        cache,
        selected,
        since_ms=t + 10,
        until_ms=t + 10,
        timezone=ZoneInfo("UTC"),
        deadline=time.monotonic() + 5,
        unreadable={},
    ) as rows:
        assert list(rows[selected[2].name])[0][3] == 20

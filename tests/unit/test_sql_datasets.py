import base64
import gzip
import json
import pathlib
import time
from contextlib import closing
from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud import SamsungHealthLocalClient
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.exceptions import SamsungHealthCloudError
from samsung_health_cloud.health_sql import query
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_forms import (
    EXERCISE,
    FITNESS_MISSION,
    SLEEP_COACHING_MISSION,
    SLEEP_COACHING_SESSION,
    STRESS,
)
from samsung_health_cloud.samsung_field_dictionary import FIELD_DICTIONARY, myotest_field_path
from samsung_health_cloud.sql_datasets import DatasetRowsOptions, dataset_rows, sql_datasets
from samsung_health_cloud.sql_execution import SqlTable, execute_sql


def obj(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def items(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [obj(item) for item in cast(list[object], value)]


def add_schemas(path: pathlib.Path, schemas: dict[str, object]) -> None:
    registry = path.parent / "metric-registry" / "registry.json"
    data = obj(cast(object, json.loads(registry.read_text())))
    obj(data["schemas"]).update(schemas)
    registry.write_text(json.dumps(data))


def packed(value: object) -> str:
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def setup_cache(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite"
    cache = HealthCache(path)
    daily = "com.samsung.shealth.vitality_score"
    with closing(cache._connect()) as db, db:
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


def test_raw_streams_include_persisted_and_untimed_records_without_registry(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite"
    cache = HealthCache(path)
    active, retired = "example.active", "example.retired"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (active,))
    cache.upsert_documents(
        retired,
        [
            {"data": {"datauuid": "private-1", "start_time": 100, "end_time": 200, "score": 8}},
            {"data": {"datauuid": "private-2", "score": 9}},
            {"data": {"datauuid": "private-3", "start_time": 300, "score": 10}},
        ],
    )
    tables = sql_datasets(cache, path)
    raw = {d.manifest_id: d for d in tables.values() if d.source == "raw_record"}
    assert set(raw) == {active, retired}
    assert all(len(d.name) <= 100 for d in raw.values())
    assert len({d.name for d in raw.values()}) == 2
    assert sql_datasets(cache, path, manifest_id=retired)[raw[retired].name] == raw[retired]
    with dataset_rows(
        cache,
        (raw[retired],),
        DatasetRowsOptions(
            since_ms=150,
            until_ms=250,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        result = list(rows[raw[retired].name])
    assert {(row[1], row[2], json.loads(cast(str, row[3]))["score"]) for row in result} == {
        (100, 200, 8),
        (None, None, 9),
    }
    assert "private" not in str(result)


def test_exercise_type_preserves_custom_and_unknown_codes(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    day = 1704067200000
    cache.upsert_documents(
        EXERCISE,
        [
            {"data": {"start_time": day + i, "exercise_type": code}}
            for i, code in enumerate((1002, 0, 82345))
        ],
    )
    table = sql_datasets(cache, path)["com_samsung_health_exercise_scalars"]
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=day,
            until_ms=day + 2,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        items = [
            dict(zip((c.name for c in table.columns), row, strict=True)) for row in rows[table.name]
        ]
    assert {
        item["exercise_type"]: (item["exercise_type_category"], item["exercise_type_status"])
        for item in items
    } == {
        1002: ("Running", "rated"),
        0: ("Custom", "rated"),
        82345: (None, "unknown"),
    }


def test_catalog_and_grouped_points(tmp_path: pathlib.Path):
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
    assert [c.name for c in scalar.payload_columns] == ["record_id", "day", "total_score"]
    selected = (datasets["stress_points"], datasets["exercise_points"])
    with dataset_rows(
        cache,
        selected,
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t + 10,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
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


def test_daily_uses_calendar_dates_in_negative_zone_and_readonly_snapshot(tmp_path: pathlib.Path):
    cache, path, daily = setup_cache(tmp_path)
    day = 1704067200000
    cache.upsert_documents(daily, [{"data": {"datauuid": "a", "day_time": day, "total_score": 80}}])
    dataset = next(ds for ds in sql_datasets(cache, path).values() if ds.manifest_id == daily)
    tz = ZoneInfo("America/Los_Angeles")
    start = int(datetime(2024, 1, 1, tzinfo=tz).timestamp() * 1000)
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=start,
            until_ms=start + 86_399_999,
            timezone=tz,
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        cache.upsert_documents(
            daily, [{"data": {"datauuid": "b", "day_time": day, "total_score": 90}}]
        )
        assert [row[1:3] for row in rows[dataset.name]] == [("2024-01-01", 80)]


def test_unreadable_and_budget(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    cache, path, _ = setup_cache(tmp_path)
    t = 1704067200000
    cache.upsert_documents(STRESS, [{"data": {"start_time": t, "binning_data": "bad"}}])
    dataset = sql_datasets(cache, path)["stress_points"]
    errors = {}
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable=errors,
        ),
    ) as rows:
        assert list(rows[dataset.name]) == []
    assert errors == {"stress_points": 1}
    monkeypatch.setattr("samsung_health_cloud.sql_datasets.MAX_BYTES", 1)
    with (
        pytest.raises(SamsungHealthCloudError, match="budget"),
        dataset_rows(
            cache,
            (dataset,),
            DatasetRowsOptions(
                since_ms=t,
                until_ms=t,
                timezone=ZoneInfo("UTC"),
                deadline=time.monotonic() + 5,
                unreadable={},
            ),
        ) as rows,
    ):
        list(rows[dataset.name])


def test_myotest_candidates_window_and_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    cache, path, _ = setup_cache(tmp_path)
    t = 1704067200000
    payload = packed(
        {
            "data": [
                {
                    "service_name": "Myotest",
                    "version": 2,
                    "advanced_metrics": [
                        {
                            "data_type": "asymmetry",
                            "chart_data": [
                                {"duration": 1, "value": -0.125},
                                {"duration": 2, "value": 2},
                            ],
                        }
                    ],
                }
            ]
        }
    )
    docs: list[dict[str, object]] = [
        {"data": {"datauuid": f"empty-{i}", "start_time": t}} for i in range(10)
    ]
    additional_docs: list[dict[str, object]] = [
        {"data": {"datauuid": "null", "start_time": t, "additional_internal": None}},
        {"data": {"datauuid": "valid", "start_time": t, "additional_internal": payload}},
        {"data": {"datauuid": "bad", "start_time": t, "additional_internal": 1}},
        {"data": {"datauuid": "outside", "start_time": t + 1, "additional_internal": "bad"}},
        {"data": {"datauuid": "broken", "start_time": t, "additional_internal": "bad"}},
    ]
    docs.extend(additional_docs)
    cache.upsert_documents(EXERCISE, docs)
    with closing(cache._connect()) as db, db:
        db.execute("UPDATE documents SET envelope_json = '{' WHERE document_id = 'broken'")
    monkeypatch.setattr("samsung_health_cloud.sql_datasets.MAX_DOCUMENTS", 3)
    dataset = sql_datasets(cache, path)["running_dynamics_points"]
    errors = {}
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable=errors,
        ),
    ) as rows:
        result = list(rows[dataset.name])
    columns = [column.name for column in dataset.columns]
    assert [
        (row[columns.index("normalized_value")], row[columns.index("value_unit")]) for row in result
    ] == [(-12.5, "%"), (None, None)]
    assert errors == {"running_dynamics_points": 2}
    monkeypatch.setattr("samsung_health_cloud.sql_datasets.MAX_DOCUMENTS", 2)
    with (
        pytest.raises(SamsungHealthCloudError, match="budget"),
        dataset_rows(
            cache,
            (dataset,),
            DatasetRowsOptions(
                since_ms=t,
                until_ms=t,
                timezone=ZoneInfo("UTC"),
                deadline=time.monotonic() + 5,
                unreadable={},
            ),
        ) as rows,
    ):
        list(rows[dataset.name])


def test_myotest_sql_self_join_decodes_workout_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    from samsung_health_cloud import myotest_source

    cache, path, _ = setup_cache(tmp_path)
    t = 1704067200000
    payload = packed(
        {
            "data": [
                {
                    "service_name": "Myotest",
                    "version": 2,
                    "advanced_metrics": [
                        {"data_type": "asymmetry", "chart_data": [{"duration": 1, "value": -0.125}]}
                    ],
                }
            ]
        }
    )
    cache.upsert_documents(
        EXERCISE,
        [
            {
                "data": {
                    "datauuid": "a",
                    "start_time": t,
                    "additional_internal": payload,
                }
            }
        ],
    )
    dataset = sql_datasets(cache, path)["running_dynamics_points"]
    original = myotest_source.project_myotest_workout
    calls = []

    def project(
        source: object,
    ) -> tuple[list[myotest_source.MyotestPoint], list[myotest_source.MyotestSeries]]:
        calls.append(source)
        return original(source)

    monkeypatch.setattr(myotest_source, "project_myotest_workout", project)
    deadline = time.monotonic() + 5
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=deadline,
            unreadable={},
        ),
    ) as rows:
        result = execute_sql(
            "SELECT a.data_type, a.normalized_value, b.value_unit FROM running_dynamics_points a "
            "JOIN running_dynamics_points b ON a.record_id = b.record_id",
            {
                dataset.name: SqlTable(
                    tuple((c.name, c.sql_type) for c in dataset.columns), rows[dataset.name]
                )
            },
            deadline=deadline,
        )
    assert result["rows"] == [["asymmetry", -12.5, "%"]]
    assert calls == [payload]


def test_myotest_sql_groups_new_dictionary_metric_without_schema_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    cache, path, _ = setup_cache(tmp_path)
    t = 1704067200000
    series = [
        {"data_type": name, "chart_data": [{"duration": 1, "value": value}]}
        for name, value in (("asymmetry", -0.125), ("effective_contact_time", 223), ("third", 50))
    ]
    series.append({"data_type": "wrong_shape", "chart_data": "invalid content"})
    cache.upsert_documents(
        EXERCISE,
        [
            {
                "data": {
                    "datauuid": "workout",
                    "start_time": t,
                    "additional_internal": packed(
                        {
                            "data": [
                                {
                                    "service_name": "Myotest",
                                    "version": 2,
                                    "advanced_metrics": series,
                                }
                            ]
                        }
                    ),
                }
            }
        ],
    )
    config = HealthConfig(cache_path=path)
    args = {
        "sql": "SELECT data_type, value_unit, COUNT(*), AVG(normalized_value) "
        "FROM running_dynamics_points GROUP BY data_type, value_unit ORDER BY data_type",
        "tables": ["running_dynamics_points"],
        "since": "2024-01-01",
        "until": "2024-01-01",
    }
    before = query(config, **args)
    assert before["rows"] == [
        ["asymmetry", "%", 1, -12.5],
        ["effective_contact_time", "ms", 1, 223],
    ]
    contact = FIELD_DICTIONARY[(EXERCISE, myotest_field_path("effective_contact_time"))]
    monkeypatch.setitem(FIELD_DICTIONARY, (EXERCISE, myotest_field_path("third")), contact)
    monkeypatch.setitem(
        FIELD_DICTIONARY, (EXERCISE, "additional_internal.Myotest.wrong_shape.score"), contact
    )
    after = query(config, **args)
    assert after["columns"] == before["columns"]
    assert after["rows"] == [*before["rows"], ["third", "ms", 1, 50]]
    assert not before.get("unreadable_records") and not after.get("unreadable_records")


def test_sleep_and_movement_intervals_overlap_and_preserve_types(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    sleep = "com.samsung.health.sleep"
    stage = "com.samsung.health.sleep_stage"
    movement = "com.samsung.health.movement"
    t = 1704067200000
    with closing(cache._connect()) as db, db:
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
        DatasetRowsOptions(
            since_ms=t + 10,
            until_ms=t + 20,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        result = [
            [dict(zip((c.name for c in ds.columns), row, strict=True)) for row in rows[ds.name]]
            for ds in selected
        ]
    assert result[0][0]["duration_ms"] == 20
    assert result[0][0]["sleep_id"] == result[1][0]["sleep_id"]
    assert result[1][0]["duration_ms"] == 10
    assert result[1][0]["stage"] == 40003
    assert (
        cast(
            dict[int, str],
            next(c for c in selected[1].columns if c.name == "stage").describe()["enum"],
        )[40003]
        == "deep"
    )
    assert "secret-sleep" not in str(result)
    assert [row["activity_level"] for row in result[2]] == [1.5, 2.5]
    assert result[2][0]["end_time_ms"] == t + 10


def test_explicit_enum_is_a_typed_scalar(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.health.antioxidant"
    t = 1704067200000
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry" / "registry.json"
    data = obj(cast(object, json.loads(registry.read_text())))
    obj(data["schemas"])[manifest] = {"fields": [{"path": ["level"], "type": "int"}]}
    registry.write_text(json.dumps(data))
    cache.upsert_documents(manifest, [{"data": {"datauuid": "a", "start_time": t, "level": 2}}])
    dataset = sql_datasets(cache, path)["com_samsung_health_antioxidant_scalars"]
    column = next(c for c in dataset.columns if c.name == "level")
    assert column.sql_type == "INTEGER"
    assert cast(dict[int, str], column.describe()["enum"])[2] == "adequate"
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        assert (
            dict(zip((c.name for c in dataset.columns), next(rows[dataset.name]), strict=True))[
                "level"
            ]
            == 2
        )


def test_sql_only_fields_and_stress_event_interval(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    activity = "com.samsung.shealth.activity_level"
    zone = "com.samsung.shealth.exercise.hr_zone"
    stress = "com.samsung.shealth.alerted_stress"
    t = 1704067200000
    with closing(cache._connect()) as db, db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')", [(activity,), (zone,), (stress,)]
        )
    registry = path.parent / "metric-registry" / "registry.json"
    data = obj(cast(object, json.loads(registry.read_text())))
    obj(data["schemas"])[activity] = {"fields": [{"path": ["activity_level"], "type": "int"}]}
    obj(data["schemas"])[zone] = {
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
    assert {c.name for c in selected[1].payload_columns} == {
        "record_id",
        "time_ms",
        "day",
        "max_hr_custom",
        "max_hr_auto",
        "at",
        "ant",
    }
    activity_code = next(c for c in selected[0].columns if c.name == "activity_level")
    assert cast(dict[int, str], activity_code.describe()["enum"])[180004] == "active"
    assert "sleep_id" not in {c.name for c in selected[2].columns}
    with dataset_rows(
        cache,
        selected,
        DatasetRowsOptions(
            since_ms=t + 10,
            until_ms=t + 10,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        assert next(iter(rows[selected[2].name]))[3] == 20


def test_exercise_zone_settings_preserve_activity_type(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.shealth.exercise.hr_zone.settings"
    t = 1704067200000
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    cache.upsert_documents(EXERCISE, [{"data": {"datauuid": "1002", "start_time": t}}])
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "linked",
                    "start_time": t,
                    "exercise_id": "1002",
                    "version": 1,
                    "zone_type": 2,
                }
            },
            {
                "data": {
                    "datauuid": "unlinked",
                    "start_time": t,
                    "exercise_id": "missing",
                    "version": True,
                    "zone_type": 99,
                }
            },
            {"data": {"datauuid": "leading-zero", "start_time": t, "exercise_id": "01002"}},
        ],
    )
    dataset = sql_datasets(cache, path)["exercise_hr_zone_settings"]
    assert (
        next(c for c in dataset.columns if c.name == "activity_type").source_path == "exercise_id"
    )
    assert next(c for c in dataset.columns if c.name == "zone_type").enum == {
        0: "max_hr_custom",
        1: "max_hr_auto",
        2: "at/ant",
        3: "hrr",
    }
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        result = list(rows[dataset.name])
    running = next(row for row in result if row[5] == 2)
    unknown = next(row for row in result if row[5] == 99)
    assert running[3:6] == ("1002", 1, 2)
    assert unknown[3:6] == (None, None, 99)
    assert any(row[3] == "01002" for row in result)
    assert "workout_id" not in {c.name for c in dataset.columns}


def test_document_projections_use_source_clocks_and_hide_private_payloads(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    best = "com.samsung.shealth.best_records"
    coaching = "com.samsung.shealth.program.sleep_coaching.session"
    photo = "com.samsung.shealth.exercise.photo"
    mood = "com.samsung.shealth.mood"
    with closing(cache._connect()) as db, db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')",
            [(m,) for m in (best, coaching, photo, mood)],
        )
    day = 1704067200000
    cache.upsert_documents(EXERCISE, [{"data": {"datauuid": "private-workout", "start_time": day}}])
    cache.upsert_documents(
        best,
        [
            {
                "data": {
                    "datauuid": "best",
                    "date": day + 100,
                    "create_time": day + 10 * 86_400_000,
                    "type": 2,
                    "extra_type": 3,
                    "value": 42,
                    "source_id": "private-workout",
                }
            }
        ],
    )
    cache.upsert_documents(
        coaching,
        [
            {
                "data": {
                    "datauuid": "coach",
                    "start_date": day,
                    "end_date": day + 86_400_000,
                    "create_time": day + 10 * 86_400_000,
                    "type": 1,
                    "mission_count": 4,
                }
            }
        ],
    )
    cache.upsert_documents(
        photo,
        [
            {
                "data": {
                    "datauuid": "private-photo",
                    "start_time": day + 200,
                    "exercise_id": "private-workout",
                    "__image_blob": "secret-image",
                    "latitude": 42,
                    "image": "secret-url",
                }
            }
        ],
    )
    cache.upsert_documents(
        mood,
        [
            {
                "data": {
                    "datauuid": "mood",
                    "start_time": day + 300,
                    "mood_type": 2,
                    "is_ai_generated": 1,
                    "note": "secret-note",
                }
            }
        ],
    )
    datasets = sql_datasets(cache, path)
    selected = tuple(
        datasets[n]
        for n in ("best_records", "sleep_coaching_sessions", "exercise_photos", "mood_entries")
    )
    start = int(datetime(2024, 1, 1, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp() * 1000)
    with dataset_rows(
        cache,
        selected,
        DatasetRowsOptions(
            since_ms=day,
            until_ms=day + 1000,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        best_row = next(iter(rows["best_records"]))
        photo_row = next(iter(rows["exercise_photos"]))
        mood_row = next(iter(rows["mood_entries"]))
    with dataset_rows(
        cache,
        selected,
        DatasetRowsOptions(
            since_ms=start,
            until_ms=start + 86_399_999,
            timezone=ZoneInfo("America/Los_Angeles"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        coaching_row = next(iter(rows["sleep_coaching_sessions"]))
    assert best_row[1:6] == (day + 100, "2024-01-01", 2, 3, 42)
    assert photo_row[1] == best_row[6] and photo_row[2:5] == (day + 200, "2024-01-01", 1)
    assert coaching_row[1:9] == ("2024-01-01", "2024-01-02", 1, 4, None, None, None, None)
    assert mood_row[3:5] == (2, 1)
    assert all(
        secret not in str((best_row, photo_row, mood_row))
        for secret in (
            "private-workout",
            "private-photo",
            "secret-image",
            "secret-url",
            "secret-note",
        )
    )


def test_sleep_coaching_missions_join_by_session_day_with_structured_answers(
    tmp_path: pathlib.Path,
):
    cache, path, _ = setup_cache(tmp_path)
    with closing(cache._connect()) as db, db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, 1, 1, '')",
            [(SLEEP_COACHING_SESSION,), (SLEEP_COACHING_MISSION,)],
        )
    first = 1704067200000
    cache.upsert_documents(
        SLEEP_COACHING_SESSION,
        [
            {
                "data": {
                    "datauuid": "private-session",
                    "start_date": first,
                    "end_date": first + 86400000,
                }
            }
        ],
    )
    cache.upsert_documents(
        SLEEP_COACHING_MISSION,
        [
            {
                "data": {
                    "datauuid": str(index),
                    "session_id": "private-session",
                    "day_index": day,
                    "create_time": first + 86400000 * 10,
                    "mission_id": "SP_SVY_01",
                    "is_done": 1,
                    "answer": answer,
                }
            }
            for index, (day, answer) in enumerate(
                [(0, "null"), (1, '["SP_SVY1_ANS_02"]'), (1, '["private/answer"]')]
            )
        ],
    )
    manifest_tables = sql_datasets(cache, path)
    sessions, missions = (
        manifest_tables[n] for n in ("sleep_coaching_sessions", "sleep_coaching_missions")
    )
    tz = ZoneInfo("Asia/Almaty")
    since = int(datetime(2024, 1, 2, tzinfo=tz).timestamp() * 1000)
    with dataset_rows(
        cache,
        (sessions, missions),
        DatasetRowsOptions(
            since_ms=since,
            until_ms=since + 86400000 - 1,
            timezone=tz,
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        (session,) = rows[sessions.name]
        results = list(rows[missions.name])
    assert len(results) == 2
    assert all(row[1:6] == (session[0], "2024-01-02", 1, "SP_SVY_01", 1) for row in results)
    assert {row[len(missions.payload_columns) - 1] for row in results} == {
        None,
        '["SP_SVY1_ANS_02"]',
    }
    assert "private-session" not in str(results)


def test_fitness_mission_uses_source_week_and_local_day(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    field = "strength_time_target"
    registry = path.parent / "metric-registry/registry.json"
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    FITNESS_MISSION: {
                        "fields": [
                            {"path": ["week"], "type": "text"},
                            {"path": [field], "type": "int"},
                        ]
                    }
                },
            }
        )
    )
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (FITNESS_MISSION,))
    tz = ZoneInfo("Asia/Almaty")
    since = int(datetime(2024, 1, 1, tzinfo=tz).timestamp() * 1000)
    cache.upsert_documents(
        FITNESS_MISSION,
        [
            {
                "data": {
                    "day_time": since,
                    "create_time": since + 86400000,
                    "week": "W01-2024",
                    field: 45,
                }
            },
            {"data": {"day_time": since + 1, "create_time": since + 86400000, "week": "W01-2024"}},
        ],
    )
    table = next(
        table
        for table in sql_datasets(cache, path, manifest_id=FITNESS_MISSION).values()
        if table.source != "raw_record"
    )
    assert {col.name: col.unit for col in table.columns}[field] == "min"
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=since,
            until_ms=since + 86400000 - 1,
            timezone=tz,
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        assert sorted(row[1:5] for row in rows[table.name]) == [
            (since, "2024-01-01", 45, "W01-2024"),
            (since + 1, "2024-01-01", None, "W01-2024"),
        ]


def test_cycle_predictions_use_utc_calendar_day_and_hide_metadata(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.shealth.cycle.prediction"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    day = 1704067200000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "private-cycle",
                    "menstruation_start_date": day,
                    "menstruation_end_date": day + 86_400_000,
                    "ovulation_date": day + 1,
                    "period": 5,
                    "ovulation_status": 4,
                    "is_menstrual_cycle_completed": 200,
                    "metadata": "secret",
                }
            }
        ],
    )
    dataset = sql_datasets(cache, path)["cycle_predictions"]
    tz = ZoneInfo("America/Los_Angeles")
    start = int(datetime(2024, 1, 1, tzinfo=tz).timestamp() * 1000)
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=start,
            until_ms=start + 86_399_999,
            timezone=tz,
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        row = dict(zip((c.name for c in dataset.columns), next(rows[dataset.name]), strict=True))
    assert row["menstruation_start_day"] == "2024-01-01"
    assert row["menstruation_end_day"] == "2024-01-02"
    assert row["ovulation_day"] is None and row["next_menstruation_start_day"] is None
    assert row["period"] == 5 and row["ovulation_status"] == 4
    assert row["is_menstrual_cycle_completed"] == 200
    assert "private-cycle" not in str(row) and "secret" not in str(row)


def test_route_scalars_use_save_time_and_hide_private_route(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.shealth.exercise.route"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    t = 1704067200000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "private-route",
                    "create_time": t,
                    "distance": 1234,
                    "duration": 5000,
                    "altitude_gain": 20,
                    "mean_grade": 3,
                    "source_data": "private-coordinates",
                    "name": "secret-name",
                }
            }
        ],
    )
    dataset = sql_datasets(cache, path)["com_samsung_shealth_exercise_route_scalars"]
    with dataset_rows(
        cache,
        (dataset,),
        DatasetRowsOptions(
            since_ms=t,
            until_ms=t,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        row = dict(zip((c.name for c in dataset.columns), next(rows[dataset.name]), strict=True))
    assert row["saved_at_ms"] == t and row["distance"] == 1234 and row["duration"] == 5000
    assert row["altitude_gain"] == 20 and row["altitude_loss"] is None and row["mean_grade"] == 3
    assert "private" not in str(row) and "secret" not in str(row)


def test_alerted_heart_rate_intervals_and_outside_points(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.shealth.alerted_heart_rate"
    t = 1704067200000
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "alert",
                    "start_time": t,
                    "end_time": t + 10,
                    "threshold": 100,
                    "heart_rate": 110,
                    "min": 105,
                    "max": 120,
                    "tag_id": 21314,
                    "binning_data": packed(
                        [
                            {
                                "start_time": t + 100,
                                "end_time": t + 110,
                                "heart_rate": 112,
                                "heart_rate_min": 108,
                                "heart_rate_max": 120,
                            }
                        ]
                    ),
                }
            }
        ],
    )
    datasets = sql_datasets(cache, path)
    interval = datasets["com_samsung_shealth_alerted_heart_rate_intervals"]
    points = next(d for d in datasets.values() if d.manifest_id == manifest and d.forms)
    with dataset_rows(
        cache,
        (interval,),
        DatasetRowsOptions(
            since_ms=t + 5,
            until_ms=t + 5,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        row = dict(zip((c.name for c in interval.columns), next(rows[interval.name]), strict=True))
    assert (row["threshold"], row["heart_rate"], row["min"], row["max"], row["alert_type"]) == (
        100,
        110,
        105,
        120,
        21314,
    )
    with dataset_rows(
        cache,
        (points,),
        DatasetRowsOptions(
            since_ms=t + 100,
            until_ms=t + 100,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        row = dict(zip((c.name for c in points.columns), next(rows[points.name]), strict=True))
    assert (row["time_ms"], row["end_time_ms"], row["heart_rate"]) == (t + 100, t + 110, 112)


def test_calorie_components_preserve_zero_and_samsung_day(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.shealth.calories_burned"
    day = 1704067200000
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry" / "registry.json"
    data = obj(cast(object, json.loads(registry.read_text())))
    obj(data["schemas"])[manifest] = {
        "fields": [
            {"path": [field], "type": "float"}
            for field in ("active_calorie", "rest_calorie", "tef_calorie")
        ]
    }
    registry.write_text(json.dumps(data))
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "calories",
                    "day_time": day,
                    "active_calorie": 0,
                    "rest_calorie": 100,
                    "tef_calorie": 10,
                }
            },
            {"data": {"datauuid": "exercise", "day_time": day, "total_exercise_calories": 0}},
        ],
    )
    table = sql_datasets(cache, path)["com_samsung_shealth_calories_burned_scalars"]
    assert all(c.unit == "kcal" for c in table.payload_columns[2:])
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=day,
            until_ms=day + 86399999,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        projected = [
            dict(zip((c.name for c in table.columns), row, strict=True)) for row in rows[table.name]
        ]
    row = next(row for row in projected if row["rest_calorie"] is not None)
    assert (row["day"], row["active_calorie"], row["rest_calorie"], row["tef_calorie"]) == (
        "2024-01-01",
        0,
        100,
        10,
    )
    assert row["total_exercise_calories"] is None
    assert (
        next(row for row in projected if row["rest_calorie"] is None)["total_exercise_calories"]
        == 0
    )


def test_daily_activity_fields_have_source_units_and_preserve_day(tmp_path: pathlib.Path):
    from samsung_health_cloud import SamsungHealthLocalClient
    from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.shealth.activity.day_summary"
    units = {
        "walk_time": "ms",
        "run_time": "ms",
        "longest_active_time": "ms",
        "floor_count": "count",
        "move_hourly_count": "count",
        "exercise_time_target": "min",
        "exercise_calorie_target": "kcal",
        "dynamic_active_time_target": "min",
        "floors_target": "count",
        "move_hourly_target": "count",
    }
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry" / "registry.json"
    data = obj(cast(object, json.loads(registry.read_text())))
    obj(data["schemas"])[manifest] = {
        "fields": [{"path": [field], "type": "float"} for field in units]
    }
    registry.write_text(json.dumps(data))
    day = 1704067200000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "day",
                    "day_time": day,
                    **{field: index for index, field in enumerate(units)},
                }
            }
        ],
    )
    config = HealthConfig(cache_path=path, timezone="UTC")
    server = create_mcp_server(config, allow_records=True)
    for field, unit in units.items():
        detail = obj(
            invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
        )
        assert detail["unit"] == unit
        assert detail["grouped_analysis_supported"]
    table = sql_datasets(cache, path)["com_samsung_shealth_activity_day_summary_scalars"]
    assert {c.name: c.unit for c in table.columns if c.name in units} == units
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=day,
            until_ms=day + 86399999,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        row = dict(zip((c.name for c in table.columns), next(rows[table.name]), strict=True))
    assert row["day"] == "2024-01-01"
    assert [row[field] for field in units] == list(range(len(units)))
    with SamsungHealthLocalClient(config) as client:
        for index, (field, unit) in enumerate(units.items()):
            result = client.analyze(
                manifest, field=field, since="2024-01-01", until="2024-01-01", group_by="day"
            )
            assert result["unit"] == unit
            assert [(b["count"], b["mean"]) for b in items(result["buckets"])] == [(1, index)]


def test_hourly_movement_uses_boolean_values_and_instant_timezone(tmp_path: pathlib.Path):
    from conftest import seed_published_catalog
    from samsung_health_cloud import SamsungHealthLocalClient
    from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

    path = tmp_path / "cache.sqlite"
    seed_published_catalog(path)
    cache = HealthCache(path)
    manifest = "com.samsung.shealth.activity.day_summary"
    field = "extra_data.hourlyDataList.moveHourly"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    instant = 1704132000000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": "day",
                    "day_time": instant - 86400000,
                    "extra_data": {
                        "hourlyDataList": [
                            {"startTime": instant - 3600000, "moveHourly": False},
                            {"startTime": instant, "moveHourly": True},
                            {"startTime": instant + 1000},
                            {"startTime": instant + 1500, "moveHourly": None},
                            {"startTime": instant + 2000, "moveHourly": 1},
                            {"startTime": instant + 3000, "moveHourly": "true"},
                        ]
                    },
                }
            },
            {
                "data": {
                    "datauuid": "without_hourly_data",
                    "day_time": instant,
                    "extra_data": {"mActivityList": []},
                }
            },
        ],
    )
    config = HealthConfig(cache_path=path, timezone="Asia/Almaty")
    server = create_mcp_server(config, allow_records=True)
    detail = obj(
        invoke_tool(server, "inventory", {"manifest_id": manifest, "field": field})["data"]
    )
    assert detail["unit"] == "boolean" and detail["grouped_analysis_supported"]
    table = next(
        t
        for t in sql_datasets(cache, path, manifest_id=manifest).values()
        if any(c.source_path == field for c in t.columns)
    )
    assert next(c for c in table.columns if c.source_path == field).sql_type == "INTEGER"
    assert obj(detail["local"])["available"] is None
    unreadable = {}
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=instant - 3600000,
            until_ms=instant + 3000,
            timezone=ZoneInfo("Asia/Almaty"),
            deadline=time.monotonic() + 5,
            unreadable=unreadable,
        ),
    ) as rows:
        projected = [
            dict(zip((c.name for c in table.columns), row, strict=True)) for row in rows[table.name]
        ]
    assert [(r["time_ms"], r["moveHourly"], r["day"]) for r in projected] == [
        (instant - 3600000, 0, "2024-01-01"),
        (instant, 1, "2024-01-02"),
        (instant + 1000, None, "2024-01-02"),
        (instant + 1500, None, "2024-01-02"),
    ]
    with SamsungHealthLocalClient(config) as client:
        result = client.analyze(
            manifest,
            field=field,
            group_by="day",
            since="2024-01-01T17:00:00Z",
            until="2024-01-01T18:00:03Z",
        )
        empty = client.analyze(
            manifest,
            field=field,
            group_by="day",
            since="2024-01-01T18:00:01Z",
            until="2024-01-01T18:00:03Z",
        )
    assert result["unit"] == "boolean" and result["unit_status"] == "known"
    assert not unreadable and "unreadable_records" not in result
    assert [(b["count"], b["mean"]) for b in items(result["buckets"])] == [(1, 0), (1, 1)]
    assert [(b["count"], b["mean"]) for b in items(empty["buckets"])] == [(0, None)]


def test_ecg_classifications_keep_codes_and_count_samples(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.health.ecg"
    labels = {
        0: "POOR_RECORDING",
        1: "SINUS_RHYTHM",
        11: "SINUS_RHYTHM_WITH_HIGH_HEART_RATE",
        2: "ATRIAL_FIBRILLATION",
        12: "ATRIAL_FIBRILLATION_WITH_HIGH_HEART_RATE",
        3: "INCONCLUSIVE_OTHER",
        4: "INCONCLUSIVE_OTHER",
        6: "INCONCLUSIVE_OTHER",
        5: "INCONCLUSIVE_HEART_RATE_OUT_OF_RANGE",
        7: "INCONCLUSIVE_HEART_RATE_OUT_OF_RANGE",
        8: "INCONCLUSIVE_HEART_RATE_OUT_OF_RANGE",
        99: None,
    }
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    add_schemas(
        path,
        {
            manifest: {
                "fields": [{"path": [f], "type": "int"} for f in ("classification", "sample_count")]
            }
        },
    )
    day = 1704067200000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": str(i),
                    "start_time": day + i,
                    "classification": code,
                    "sample_count": i,
                }
            }
            for i, code in enumerate(labels)
        ],
    )
    config = HealthConfig(cache_path=path, timezone="UTC")
    server = create_mcp_server(config, allow_records=True)
    detail = invoke_tool(server, "inventory", {"manifest_id": manifest, "field": "classification"})[
        "data"
    ]
    assert "EcgDataTypeHandler" in cast(
        str, obj(obj(obj(detail)["category_scales"])["records"])["evidence"]
    )
    count_detail = invoke_tool(
        server, "inventory", {"manifest_id": manifest, "field": "sample_count"}
    )["data"]
    assert obj(count_detail)["unit"] == "count"
    table = sql_datasets(cache, path)["com_samsung_health_ecg_scalars"]
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=day,
            until_ms=day + 86400000,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        projected = [
            dict(zip((c.name for c in table.columns), row, strict=True)) for row in rows[table.name]
        ]
    assert {row["classification"]: row["classification_category"] for row in projected} == labels
    assert all(row["record_id"] and cast(int, row["time_ms"]) >= day for row in projected)
    assert sorted(cast(int, row["sample_count"]) for row in projected) == list(range(len(labels)))
    assert (
        next(row for row in projected if row["classification"] == 99)["classification_status"]
        == "unknown"
    )
    with SamsungHealthLocalClient(config) as client:
        result = client.analyze(
            manifest, field="classification", since="2024-01-01", until="2024-01-01", group_by="day"
        )
    bucket = items(result["buckets"])[0]
    assert "mean" not in bucket
    distribution = obj(obj(bucket["category_distributions"])["records"])
    assert distribution["unknown_count"] == 1
    assert (
        next(c for c in items(distribution["categories"]) if c["label"] == "INCONCLUSIVE_OTHER")[
            "count"
        ]
        == 3
    )


def test_ages_percent_preserves_value_and_samsung_date(tmp_path: pathlib.Path):
    from samsung_health_cloud import SamsungHealthLocalClient
    from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

    cache, path, _ = setup_cache(tmp_path)
    manifest = "com.samsung.health.advanced_glycation_endproduct"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry" / "registry.json"
    data = obj(cast(object, json.loads(registry.read_text())))
    obj(data["schemas"])[manifest] = {
        "fields": [{"path": ["score"], "type": "int"}, {"path": ["percent"], "type": "int"}]
    }
    registry.write_text(json.dumps(data))
    day = 1704099600000
    cache.upsert_documents(
        manifest, [{"data": {"datauuid": "age", "day_time": day, "score": 250, "percent": 0}}]
    )
    config = HealthConfig(cache_path=path, timezone="UTC")
    detail = invoke_tool(
        create_mcp_server(config, allow_records=True),
        "inventory",
        {"manifest_id": manifest, "field": "percent"},
    )["data"]
    assert obj(detail)["unit"] == "percent" and obj(detail)["grouped_analysis_supported"]
    assert "unconfirmed" in cast(
        str, obj(obj(obj(detail)["documented_semantics"])["provenance"])["caveat"]
    )
    table = sql_datasets(cache, path)["com_samsung_health_advanced_glycation_endproduct_scalars"]
    assert next(c for c in table.columns if c.name == "percent").unit == "percent"
    with dataset_rows(
        cache,
        (table,),
        DatasetRowsOptions(
            since_ms=day - 36000000,
            until_ms=day + 36000000,
            timezone=ZoneInfo("UTC"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        row = dict(zip((c.name for c in table.columns), next(rows[table.name]), strict=True))
    assert (row["day"], row["score"], row["percent"]) == ("2024-01-01", 250, 0)
    with SamsungHealthLocalClient(config) as client:
        result = client.analyze(
            manifest, field="percent", since="2024-01-01", until="2024-01-01", group_by="day"
        )
    assert result["unit"] == "percent"
    assert [(b["count"], b["mean"]) for b in items(result["buckets"])] == [(1, 0)]


def test_step_and_floor_scalars_keep_independent_sources_and_times(tmp_path: pathlib.Path):
    cache, path, _ = setup_cache(tmp_path)
    step = "com.samsung.health.step_count"
    daily = "com.samsung.shealth.tracker.pedometer_day_summary"
    floors = "com.samsung.health.floors_climbed"
    fields = {
        step: ("run_step", "walk_step"),
        daily: ("run_step_count", "walk_step_count"),
        floors: ("floor",),
    }
    with closing(cache._connect()) as db, db:
        db.executemany("INSERT INTO manifests VALUES (?, 1, 1, '')", [(name,) for name in fields])
    add_schemas(
        path,
        {
            step: {"fields": [{"path": ["count"], "type": "int"}]},
            daily: {"fields": [{"path": [field], "type": "int"} for field in fields[daily]]},
            floors: {"fields": [{"path": ["floor"], "type": "float"}]},
        },
    )
    day = 1704067200000
    cache.upsert_documents(
        step,
        [{"data": {"datauuid": "s", "start_time": day + 1000, "run_step": 0, "walk_step": 12}}],
    )
    cache.upsert_documents(
        daily,
        [{"data": {"datauuid": "d", "day_time": day, "run_step_count": 3, "walk_step_count": 30}}],
    )
    cache.upsert_documents(
        floors, [{"data": {"datauuid": "f", "start_time": day + 2000, "floor": 1.5}}]
    )
    config = HealthConfig(cache_path=path, timezone="UTC")
    server = create_mcp_server(config, allow_records=True)
    expected = {step: (0, 12), daily: (3, 30), floors: (1.5,)}
    with SamsungHealthLocalClient(config) as client:
        for manifest, names in fields.items():
            table = sql_datasets(cache, path)[manifest.replace(".", "_") + "_scalars"]
            with dataset_rows(
                cache,
                (table,),
                DatasetRowsOptions(
                    since_ms=day,
                    until_ms=day + 86399999,
                    timezone=ZoneInfo("UTC"),
                    deadline=time.monotonic() + 5,
                    unreadable={},
                ),
            ) as rows:
                row = dict(
                    zip((c.name for c in table.columns), next(rows[table.name]), strict=True)
                )
            assert tuple(row[field] for field in names) == expected[manifest]
            assert row["day"] == "2024-01-01"
            if manifest != daily:
                assert row["time_ms"] == day + (1000 if manifest == step else 2000)
            for field, value in zip(names, expected[manifest], strict=True):
                detail = invoke_tool(
                    server, "inventory", {"manifest_id": manifest, "field": field}
                )["data"]
                assert obj(detail)["unit"] == "count" and obj(detail)["grouped_analysis_supported"]
                result = client.analyze(
                    manifest, field=field, since="2024-01-01", until="2024-01-01", group_by="day"
                )
                assert result["unit"] == "count" and items(result["buckets"])[0]["mean"] == value


def test_activity_day_relative_tables_use_samsung_date_and_validate_points(tmp_path: pathlib.Path):
    from conftest import seed_published_catalog
    from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool

    path = tmp_path / "cache.sqlite"
    seed_published_catalog(path)
    cache = HealthCache(path)
    manifest = "com.samsung.shealth.activity.day_summary"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    day = 1704067200000
    payload = {
        "mActivityList": [
            {"mStartTime": 0, "mEndTime": 600000, "mDuration": 600000},
            {"mStartTime": 1, "mEndTime": 2, "mDuration": 2},
            {"mStartTime": True, "mEndTime": 2, "mDuration": 1},
            {"mStartTime": 86399999, "mEndTime": 86400000, "mDuration": 1},
            {"mStartTime": 5, "mEndTime": 4, "mDuration": 0},
            {},
        ],
        "mUnitDataList": [
            {"mStartTime": 0, "mTimeUnit": 600000},
            {"mStartTime": 85800000, "mTimeUnit": 600000},
            {"mStartTime": 86400000, "mTimeUnit": 1},
            {"mStartTime": 3, "mTimeUnit": "600000"},
        ],
    }
    cache.upsert_documents(
        manifest,
        [
            {"data": {"datauuid": "one", "day_time": day, "extra_data": packed(payload)}},
            {"data": {"datauuid": "two", "day_time": day + 86400000, "extra_data": payload}},
            {"data": {"datauuid": "missing", "day_time": day}},
            {"data": {"datauuid": "invalid-date", "day_time": day + 1, "extra_data": payload}},
        ],
    )
    tables = sql_datasets(cache, path, manifest_id=manifest)
    names = ("activity_day_intervals", "activity_day_units")
    selected = tuple(tables[name] for name in names)
    server = create_mcp_server(
        HealthConfig(cache_path=path, timezone="Asia/Almaty"), allow_records=True
    )
    inventory = invoke_tool(server, "inventory", {"manifest_id": manifest})["data"]
    assert set(names) <= {table["name"] for table in items(obj(inventory)["sql_tables"])}
    assert selected[0].columns[2].source_path == "extra_data.mActivityList[]"
    assert selected[1].payload_columns[-1].unit == "ms"
    with dataset_rows(
        cache,
        selected,
        DatasetRowsOptions(
            since_ms=day - 5 * 3600000,
            until_ms=day + 17 * 3600000,
            timezone=ZoneInfo("Asia/Almaty"),
            deadline=time.monotonic() + 5,
            unreadable={},
        ),
    ) as rows:
        intervals, units = (list(rows[name]) for name in names)
    assert [row[1:6] for row in intervals] == [
        ("2024-01-01", 0, 0, 600000, 600000),
        ("2024-01-01", 3, 86399999, 86400000, 1),
    ]
    assert [row[1:5] for row in units] == [
        ("2024-01-01", 0, 0, 600000),
        ("2024-01-01", 1, 85800000, 600000),
    ]
    assert intervals[0][0] == units[0][0]
    deadline = time.monotonic() + 5
    with dataset_rows(
        cache,
        selected,
        DatasetRowsOptions(
            since_ms=day - 5 * 3600000,
            until_ms=day + 17 * 3600000,
            timezone=ZoneInfo("Asia/Almaty"),
            deadline=deadline,
            unreadable={},
        ),
    ) as rows:
        result = execute_sql(
            "SELECT i.day, i.start_offset_ms, u.duration_ms FROM activity_day_intervals i "
            "JOIN activity_day_units u ON i.record_id = u.record_id "
            "AND i.start_offset_ms = u.start_offset_ms",
            {
                table.name: SqlTable(
                    tuple((c.name, c.sql_type) for c in table.columns), rows[table.name]
                )
                for table in selected
            },
            deadline=deadline,
        )
    assert result["rows"] == [["2024-01-01", 0, 600000]]


def test_workout_heart_rate_thresholds_join_and_discovery(tmp_path: pathlib.Path):
    from samsung_health_cloud.metric_discovery import (
        SearchSources,
        field_detail,
        measurement_forms,
        search,
    )

    cache, path, _ = setup_cache(tmp_path)
    t = 1704067200000
    workouts = [
        (
            "private-full",
            {
                "type": 2,
                "at": 0,
                "ant": 165,
                "max_hr_custom": 190,
                "max_hr_auto": 185,
                "rhr": 52,
                "is_valid": False,
            },
        ),
        ("private-partial", {"type": 99, "at": "bad", "ant": 0, "is_valid": 1}),
        ("private-missing", None),
        ("private-malformed", "bad"),
    ]
    cache.upsert_documents(
        EXERCISE,
        [
            {
                "data": {
                    "datauuid": ident,
                    "start_time": t + i,
                    "live_data": packed([{"start_time": t + i, "heart_rate": 120 + i}]),
                    "sensing_status": packed({"heart_rate": value}),
                }
            }
            for i, (ident, value) in enumerate(workouts)
        ],
    )
    result = query(
        HealthConfig(cache_path=path),
        sql="SELECT p.heart_rate, h.type, h.at, h.ant, h.max_hr_custom, h.max_hr_auto, h.rhr, h.is_valid, h.workout_id "
        "FROM exercise_points p LEFT JOIN exercise_heart_rate_thresholds h ON p.workout_id = h.workout_id ORDER BY p.heart_rate",
        tables=["exercise_points", "exercise_heart_rate_thresholds"],
        since="2024-01-01",
        until="2024-01-01",
    )
    rows = result["rows"]
    assert rows[0][:8] == [120, 2, 0, 165, 190, 185, 52, 0]
    assert rows[1][:8] == [121, 99, None, 0, None, None, None, None]
    assert rows[2][:8] == [122, None, None, None, None, None, None, None]
    assert rows[3][:8] == [123, None, None, None, None, None, None, None]
    assert rows[0][8] != "private-full" and "private-" not in str(result)
    assert result.get("unreadable_records", {})["exercise_heart_rate_thresholds"] == 1
    field = "sensing_status.heart_rate.ant"
    assert any(item["field"] == field for item in measurement_forms(EXERCISE, True))
    assert any(
        item.get("field") == field
        for item in search({}, "available", field, (20, 0), SearchSources(frozenset({EXERCISE})))[
            "matches"
        ]
    )
    assert any(
        item.get("field") == field
        for item in search(
            {}, "available", "anaerobic threshold", (20, 0), SearchSources(frozenset({EXERCISE}))
        )["matches"]
    )
    detail = field_detail({}, EXERCISE, field, (False, True, True, True, False))
    assert detail["unit"] == "bpm"
    assert obj(detail["sql"])["table"] == "exercise_heart_rate_thresholds"
    assert obj(detail["documented_semantics"])["source_path"] == field


def test_source_attribution_across_streams_and_linked_sleep(tmp_path: pathlib.Path):
    from conftest import seed_published_catalog
    from samsung_health_cloud.device_sources import DEVICE_PROFILE

    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    cache = HealthCache(path)
    (path.parent / "metric-registry").mkdir()
    (path.parent / "metric-registry" / "registry.json").write_text(
        '{"version":1,"schemas":{"com.samsung.health.weight":{"fields":[{"path":["body_fat"],"type":"float"}]}}}'
    )
    day = 1704067200000
    phone, watch = "phone-identifier", "watch-identifier"
    cache.upsert_documents(
        DEVICE_PROFILE,
        [
            {"data": {"deviceuuid": phone, "model": "SM-S911B", "name": "private-label"}},
            {"data": {"deviceuuid": watch, "model": "SM-L350"}},
        ],
    )
    cache.upsert_documents(
        "com.samsung.health.weight",
        [
            {
                "data": {
                    "start_time": day,
                    "body_fat": 23,
                    "pkg_name": "com.picooc.app",
                    "deviceuuid": phone,
                }
            }
        ],
    )
    cache.upsert_documents(
        "com.samsung.health.sleep",
        [
            {
                "data": {
                    "datauuid": "sleep",
                    "start_time": day,
                    "end_time": day + 3600000,
                    "deviceuuid": watch,
                }
            }
        ],
    )
    cache.upsert_documents(
        "com.samsung.health.sleep_stage",
        [
            {
                "data": {
                    "sleep_id": "sleep",
                    "start_time": day,
                    "end_time": day + 3600000,
                    "stage": 40003,
                    "deviceuuid": phone,
                    "pkg_name": "com.samsung.health",
                    "source_pkg_name": "com.samsung.watch",
                }
            }
        ],
    )
    datasets = sql_datasets(cache, path)
    weight = "com_samsung_health_weight_scalars"
    stages = "com_samsung_health_sleep_stage_intervals"
    sessions = "com_samsung_health_sleep_intervals"
    result = query(
        HealthConfig(cache_path=path, timezone="UTC"),
        sql="SELECT w.source_app_id, w.source_device_model, s.reported_source_app_id, "
        "s.source_device_model, p.source_device_model, w.source_device_key = s.source_device_key "
        "FROM com_samsung_health_weight_scalars w CROSS JOIN com_samsung_health_sleep_stage_intervals s "
        "JOIN com_samsung_health_sleep_intervals p ON s.sleep_id = p.sleep_id",
        tables=[weight, stages, sessions],
        since="2024-01-01",
        until="2024-01-01",
    )
    assert result["rows"] == [
        ["com.picooc.app", "SM-S911B", "com.samsung.watch", "SM-S911B", "SM-L350", 1]
    ]
    profiles = next(ds for ds in datasets.values() if ds.manifest_id == DEVICE_PROFILE)
    with dataset_rows(
        cache,
        (profiles,),
        DatasetRowsOptions(day, day + 3600000, ZoneInfo("UTC"), time.monotonic() + 5, {}),
    ) as rows:
        projected = list(rows[profiles.name])
    assert len(projected) == 2
    assert phone not in str(projected) and watch not in str(projected)
    assert "private-label" not in str(projected)

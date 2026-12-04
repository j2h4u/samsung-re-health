import json
import pathlib
from contextlib import closing
from typing import cast

import pytest

from conftest import seed_published_catalog
from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_definitions import RegistrySchema, field_selection_policy

WEIGHT = "com.samsung.health.weight"
SCORE = "com.samsung.shealth.vitality_score"


def _object(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    assert all(isinstance(key, str) for key in value)
    return cast(dict[str, object], value)


def _array(value: object) -> list[object]:
    assert isinstance(value, list)
    return cast(list[object], value)


def test_energy_activity_units_and_daily_values_are_consistent(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (SCORE,))
    units = {
        **{
            base + suffix: unit
            for base, unit in (
                ("mvpa_time", "ms"),
                ("mvpa_impulse", "bpm"),
                ("activity_balance", "ratio"),
            )
            for suffix in (
                "",
                "_range_min",
                "_range_max",
                "_optimal_range_min",
                "_optimal_range_max",
            )
        },
        **dict.fromkeys(
            (
                "activity_balance_short_term_activity",
                "activity_balance_long_term_activity",
                "active_time_scale",
                "mvpa_time_scale",
                "mvpa_impulse_scale",
                "activity_balance_scale",
            )
        ),
    }
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    SCORE: {
                        "fields": [
                            {"path": [field], "type": "float"} for field in (*units, "total_score")
                        ]
                    }
                },
            }
        )
    )
    cache.upsert_documents(
        SCORE,
        [
            {"data": {"datauuid": "one", "day_time": 1704067200000, **dict.fromkeys(units, 0)}},
            {
                "data": {
                    "datauuid": "two",
                    "day_time": 1704153600000,
                    "total_score": 1,
                    **dict.fromkeys(units, None),
                }
            },
        ],
    )
    server = create_mcp_server(
        HealthConfig(cache_path=path, timezone="America/Los_Angeles"), allow_records=True
    )

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return result["data"]

    inventory = call("inventory", {"manifest_id": SCORE})
    table = next(
        t
        for t in _array(_object(inventory)["sql_tables"])
        if _object(t)["name"] == "com_samsung_shealth_vitality_score_scalars"
    )
    columns = {_object(c)["name"]: c for c in _array(_object(table)["columns"])}
    for field, unit in units.items():
        detail = call("inventory", {"manifest_id": SCORE, "field": field})
        result = call(
            "analyze",
            {
                "health_type": SCORE,
                "field": field,
                "group_by": "day",
                "since": "2024-01-01",
                "until": "2024-01-02",
            },
        )
        assert (
            _object(detail)["unit"]
            == _object(_object(columns)[field])["unit"]
            == _object(result)["unit"]
            == unit
        )
        assert (
            _object(detail)["unit_status"]
            == _object(_object(columns)[field])["unit_status"]
            == _object(result)["unit_status"]
            == ("known" if unit else "unknown")
        )
        assert [
            (_object(b)["count"], _object(b)["mean"]) for b in _array(_object(result)["buckets"])
        ] == [(1, 0), (0, None)]
    rows = _object(
        call(
            "query",
            {
                "sql": "SELECT day, mvpa_time FROM com_samsung_shealth_vitality_score_scalars ORDER BY day",
                "tables": [_object(table)["name"]],
                "since": "2024-01-01",
                "until": "2024-01-02",
            },
        )
    )["rows"]
    assert rows == [["2024-01-01", 0], ["2024-01-02", None]]


def test_discovery_and_selected_records(tmp_path: pathlib.Path):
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

    def field(name: str, description: str):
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

    def call(tool: str, args: dict[str, object]):
        return invoke_tool(server, tool, args)["data"]

    assert _object(call("inventory", {}))["records"] == 1
    assert _object(call("inventory", {"manifest_id": "weight"}))["records"] == 1
    assert (
        _object(_array(_object(call("inventory", {"query": "energy score"}))["matches"])[0])[
            "field"
        ]
        == "total_score"
    )
    assert _object(call("inventory", {"group": "Body measurements"}))["types"] == [WEIGHT]
    assert _object(call("inventory", {"group": "Needs classification"}))["types"] == [
        "unknown.type"
    ]
    matches = _object(call("inventory", {"query": " BODY-fat "}))["matches"]
    assert _object(call("inventory", {"query": "Body—Fat"}))["matches"] == matches
    assert _object(call("inventory", {"query": "fat body"}))["matches"] == matches
    assert _object(call("inventory", {"query": "percent fat body", "limit": 1}))["total"] == 1
    second = call("inventory", {"query": "fat body", "limit": 1, "offset": 1})
    assert _object(second)["matches"] == _array(matches)[1:2]
    assert _object(call("inventory", {"query": 'absent" OR fat'}))["matches"] == []
    assert (
        _object(_array(matches)[0])["manifest_id"] == WEIGHT
        and _object(_array(matches)[0])["field"] == "body_fat"
    )
    assert {_object(m)["manifest_id"] for m in _array(matches)} == {WEIGHT, "unknown.type"}
    detail = call("inventory", {"manifest_id": WEIGHT, "field": "body_fat"})
    assert _object(detail)["unit"] == "percent" and _object(detail)["schema_revision"] == 4
    assert (
        _object(_object(detail)["formula"])["expression"] == "body fat mass / total body mass * 100"
    )
    assert (
        _object(_object(detail)["local"])["available"]
        and _object(_object(detail)["read_records"])["available"]
    )
    score = call("inventory", {"manifest_id": SCORE, "field": "total_score"})
    assert (
        not _object(_object(score)["local"])["available"]
        and not _object(_object(score)["read_records"])["available"]
    )
    assert _object(_object(score)["energy_score"])["components"] == [
        "sleep",
        "activity",
        "heart rate",
    ]
    record = _array(
        _object(
            call(
                "read_records",
                {
                    "manifest_id": "weight",
                    "field": "body_fat",
                    "limit": 1,
                },
            )
        )["records"]
    )[0]
    assert record == {"start_time": 1700000000000, "body_fat": 22.5}
    assert not invoke_tool(
        server, "read_records", {"manifest_id": "weight", "field": "private_note"}
    )["ok"]
    disabled = create_mcp_server(HealthConfig(cache_path=path))
    assert not _object(
        _object(
            _object(
                invoke_tool(
                    disabled,
                    "inventory",
                    {
                        "manifest_id": WEIGHT,
                        "field": "body_fat",
                    },
                )
            )["data"]
        )["read_records"]
    )["available"]
    registry.unlink()
    discovery = _object(_object(call("inventory", {}))["discovery"])
    assert discovery["registry"] == "unavailable"
    assert discovery["classification_complete"] is False


def test_inventory_search_finds_category_duration_and_resting_tag(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    seed_published_catalog(path)
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)

    result = invoke_tool(server, "inventory", {"query": "duration deep sleep", "limit": 1})
    duration = _object(_array(_object(result["data"])["matches"])[0])
    assert duration["unit"] == "ms"
    assert duration["sql"] == {
        "table": "com_samsung_health_sleep_stage_intervals",
        "column": "duration_ms",
        "filter_column": "stage",
        "filter_value": 40003,
    }

    result = invoke_tool(server, "inventory", {"query": "daily resting heart rate", "limit": 1})
    resting = _object(_array(_object(result["data"])["matches"])[0])
    assert (resting["manifest_id"], resting["field"]) == ("com.samsung.health.heart_rate", "tag_id")
    detail = invoke_tool(
        server, "inventory", {"manifest_id": resting["manifest_id"], "field": resting["field"]}
    )
    assert _object(_object(detail["data"])["documented_semantics"])["enum"] == {
        "21301": "Resting",
        "21311": "Automatic resting",
        "21313": "Continuous",
        "21316": "Daily resting",
    }


def test_inventory_search_lands_on_intraday_recovery(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    with closing(HealthCache(path)._connect()) as db, db:
        db.execute(
            "INSERT INTO manifests VALUES (?, 1, 1, '')", ("com.samsung.shealth.training_load",)
        )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(server, "inventory", {"query": "recovery time intraday", "limit": 1})
    card = _object(_array(_object(result["data"])["matches"])[0])
    assert (card["field"], card["time_field"], card["unit"]) == (
        "binning_data.recovery_time",
        "time_in_millis",
        "min",
    )
    assert card["sql"] == {
        "table": "com_samsung_shealth_training_load_binning_data_points_time_in_millis",
        "column": "recovery_time",
    }


def test_inventory_taxonomy_covers_published_schemas(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    from samsung_health_cloud import metric_discovery

    path = tmp_path / "cache.sqlite3"
    registry_only = "com.samsung.health.registry_only_fixture"
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    WEIGHT: {"schema_revision": 4, "manifest_version": 2, "fields": []},
                    SCORE: {"schema_revision": 1, "fields": []},
                    registry_only: {"fields": []},
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path))

    def call(args: dict[str, object]):
        result = invoke_tool(server, "inventory", args)
        assert result["ok"], result
        return result["data"]

    opened = _object(call({"manifest_id": WEIGHT}))
    assert {
        key: opened[key]
        for key in ("manifest_id", "records", "group", "schema_revision", "manifest_version")
    } == {
        "manifest_id": WEIGHT,
        "records": 0,
        "group": "Body measurements",
        "schema_revision": 4,
        "manifest_version": 2,
    }
    assert _array(opened["measurement_forms"]) == []
    registry_opened = _object(call({"manifest_id": registry_only}))
    assert registry_opened["records"] == 0
    assert registry_opened["group"] == "Needs classification"
    assert _array(registry_opened["measurement_forms"]) == []

    overview = _object(call({}))
    discovery = _object(overview["discovery"])
    groups = [_object(item)["name"] for item in _array(discovery["groups"])]
    members = [
        name
        for group in groups
        for name in _array(_object(call({"group": cast(str, group)}))["types"])
    ]
    assert len(members) == len(set(members)) == 3
    assert set(members) == {WEIGHT, SCORE, registry_only}
    assert discovery["classification_complete"] is False

    monkeypatch.setitem(metric_discovery.GROUP_BY_MANIFEST, registry_only, "Health measurements")
    assert _object(call({"manifest_id": registry_only}))["group"] == "Health measurements"
    assert _object(_object(call({}))["discovery"])["classification_complete"] is True

    monkeypatch.delitem(metric_discovery.GROUP_BY_MANIFEST, WEIGHT)
    assert _object(call({"group": "Body measurements"}))["types"] == []
    assert WEIGHT in _array(_object(call({"group": "Needs classification"}))["types"])
    assert _object(_object(call({}))["discovery"])["classification_complete"] is False
    registry.write_text(json.dumps({"version": 1, "schemas": {}}))
    assert _object(_object(call({}))["discovery"])["classification_complete"] is False
    registry.unlink()
    assert _object(_object(call({}))["discovery"])["classification_complete"] is False


def test_energy_score_components_are_discoverable_and_match_grouped_sql(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (SCORE,))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    labels = {
        "sleep_score": "Sleep",
        "activity_score": "Activity",
        "shr_score": "Sleeping heart rate",
        "shrv_score": "Sleeping heart rate variability",
    }
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    SCORE: {
                        "fields": [
                            {"path": [name], "type": "float"} for name in ("total_score", *labels)
                        ]
                    }
                },
            }
        )
    )
    cache.upsert_documents(
        SCORE,
        [
            {
                "data": {
                    "datauuid": "a",
                    "day_time": 1704067200000,
                    "total_score": 70,
                    "sleep_score": 75,
                    "activity_score": 65,
                    "shr_score": 90,
                    "shrv_score": 85,
                }
            },
            {
                "data": {
                    "datauuid": "b",
                    "day_time": 1704153600000,
                    "total_score": 73,
                    "sleep_score": 79,
                    "activity_score": 72,
                    "shr_score": 91,
                }
            },
        ],
    )
    server = create_mcp_server(
        HealthConfig(cache_path=path, timezone="America/Los_Angeles"), allow_records=True
    )

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return result["data"]

    total = call("inventory", {"manifest_id": SCORE, "field": "total_score"})
    assert _object(_object(total)["energy_score"])["component_fields"] == labels
    found = _object(call("inventory", {"query": "Energy Score"}))["matches"]
    assert {_object(match)["field"] for match in _array(found)} == {"total_score", *labels}
    assert _object(_array(found)[0])["field"] == "total_score"
    window = {"since": "2024-01-01", "until": "2024-01-02"}
    sql = call(
        "query",
        {
            "sql": (
                "SELECT COUNT(sleep_score), AVG(sleep_score), "
                "COUNT(activity_score), AVG(activity_score), "
                "COUNT(shr_score), AVG(shr_score), COUNT(shrv_score), AVG(shrv_score) "
                "FROM com_samsung_shealth_vitality_score_scalars"
            ),
            "tables": ["com_samsung_shealth_vitality_score_scalars"],
            **window,
        },
    )
    expected_sql_row: list[object] = []
    for field, label in labels.items():
        detail = call("inventory", {"manifest_id": SCORE, "field": field})
        assert _object(detail)["display_name"] == f"Energy Score: {label}"
        assert _object(detail)["unit"] == "score" and _object(detail)["grouped_analysis_supported"]
        result = call(
            "analyze", {"health_type": SCORE, "field": field, "group_by": "week", **window}
        )
        bucket = _object(_array(_object(result)["buckets"])[0])
        assert bucket["count"] == (1 if field == "shrv_score" else 2)
        expected_sql_row.extend([bucket["count"], bucket["mean"]])
    assert _object(sql)["rows"] == [expected_sql_row]


def test_sleep_combined_fields_keep_source_units_and_session_start(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.shealth.sleep_combined"
    table = "com_samsung_shealth_sleep_combined_scalars"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    values = {
        "sleep_cycle": 4,
        "movement_awakening": 9.25,
        "physical_recovery": 16.5,
        "mental_recovery": 41.5,
    }
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {"path": [field], "type": "int" if field == "sleep_cycle" else "float"}
                            for field in values
                        ]
                    }
                },
            }
        )
    )
    cache.upsert_documents(
        manifest, [{"data": {"start_time": 1704063600000, "end_time": 1704092400000, **values}}]
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    window = {"since": "2023-12-31", "until": "2023-12-31"}

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return result["data"]

    for field, value in values.items():
        detail = call("inventory", {"manifest_id": manifest, "field": field})
        assert _object(detail)["unit"] == ("count" if field == "sleep_cycle" else "percent")
        assert _object(_object(detail)["measurement_form"])["time_field"] == "start_time"
        result = call(
            "analyze", {"health_type": manifest, "field": field, "group_by": "day", **window}
        )
        assert [
            (_object(b)["count"], _object(b)["mean"]) for b in _array(_object(result)["buckets"])
        ] == [(1, value)]
    rows = call(
        "query",
        {
            "sql": "SELECT sleep_cycle, movement_awakening, physical_recovery, mental_recovery FROM com_samsung_shealth_sleep_combined_scalars",
            "tables": [table],
            **window,
        },
    )
    assert _object(rows)["rows"] == [list(values.values())]


@pytest.mark.parametrize(
    ("stream", "values", "missing", "units"),
    [
        ("blood_pressure", {"systolic": 110, "diastolic": 70, "mean": 0}, {"mean"}, ("mmHg",) * 3),
        ("exercise", {"sweat_loss": 100}, set(), ("mL",)),
        (
            "respiratory_rate",
            {"average": 15, "lower_limit": 0, "upper_limit": 0},
            set(),
            ("breaths/min",) * 3,
        ),
        (
            "respiratory_rate",
            {"average": 15, "lower_limit": 12, "upper_limit": 18},
            set(),
            ("breaths/min",) * 3,
        ),
        (
            "nutrition",
            {"protein": 12.5, "sodium": 180, "vitamin_c": 0},
            set(),
            ("g", "mg", "percent"),
        ),
        ("com.samsung.shealth.breathing", {"cycle": 6}, set(), ("count",)),
        ("com.samsung.shealth.stress", {"min": 0, "max": 48}, set(), ("score", "score")),
        (
            "oxygen_saturation",
            {"min": 91, "max": 99, "low_duration": 0},
            set(),
            ("percent", "percent", "s"),
        ),
        (
            "skin_temperature",
            {"baseline": 32, "lower_bound": 31, "upper_bound": 33, "min": 30, "max": 34},
            set(),
            ("°C",) * 5,
        ),
        (
            "com.samsung.shealth.vitals.daily",
            {
                "shr_average": 63,
                "shrv_baseline_min": 24,
                "spo2_baseline_max": 99,
                "respiratory_rate_average": 16,
                "skin_temp_baseline": 32,
                "skin_temp_baseline_min": -1,
            },
            {"skin_temp_baseline_min"},
            ("bpm", "ms", "percent", "breaths/min", "°C", "°C"),
        ),
        (
            "com.samsung.shealth.vitality_score",
            {"shr_value": 63, "prev_shrv_avg": 33, "shrv_baseline_max": 50},
            set(),
            ("bpm", "ms", "ms"),
        ),
        (
            "com.samsung.shealth.exercise.max_heart_rate",
            {"at_heart_rate": 134, "ant_heart_rate": 164},
            set(),
            ("bpm", "bpm"),
        ),
    ],
)
def test_confirmed_scalar_metrics_agree_between_mcp_tools(
    tmp_path: pathlib.Path,
    stream: str,
    values: dict[str, int | float],
    missing: set[str],
    units: tuple[str | None, ...],
):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    mid = stream if stream.startswith("com.samsung.") else "com.samsung.health." + stream
    table = mid.replace(".", "_") + "_scalars"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (mid,))
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    mid: {
                        "fields": [
                            {
                                "type": "float",
                                "path": [field],
                                "attributes": {"unit": "percent"}
                                if stream == "respiratory_rate"
                                else {},
                            }
                            for field in values
                        ]
                    },
                },
            }
        )
    )
    cache.upsert_documents(
        mid, [{"data": {"start_time": 1704067200000, "day_time": 1704067200000, **values}}]
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    window = {"since": "2024-01-01", "until": "2024-01-01"}

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return result["data"]

    expected = {field: None if field in missing else value for field, value in values.items()}
    for (field, value), unit in zip(expected.items(), units, strict=True):
        detail = call("inventory", {"manifest_id": mid, "field": field})
        assert _object(detail)["unit"] == unit
        assert _object(_object(detail)["local"])["available"] == (value is not None)
        result = call("analyze", {"health_type": mid, "field": field, "group_by": "week", **window})
        (bucket,) = _array(_object(result)["buckets"])
        assert (_object(bucket)["count"], _object(bucket)["mean"]) == (
            int(value is not None),
            value,
        )
    sql = call(
        "query",
        {
            # Identifiers come from the parametrized local schema fixture.
            "sql": f"SELECT {', '.join(values)} FROM {table}",  # noqa: S608
            "tables": [table],
            **window,
        },
    )
    assert _object(sql)["rows"] == [list(expected.values())]
    (record,) = _array(
        _object(call("read_records", {"manifest_id": mid, "fields": list(values), **window}))[
            "records"
        ]
    )
    assert {field: _object(record)[field] for field in values} == expected


def test_vitals_counts_graph_positions_by_label(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.shealth.vitals.daily"
    table = "com_samsung_shealth_vitals_daily_scalars"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    cache.upsert_documents(
        manifest,
        [
            {"data": {"day_time": 1704067200000 + i * 86400000, "shr_level_pos": code}}
            for i, code in enumerate((0, 5, 6, 14, 15, 20, -1, 21))
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    window = {"since": "2024-01-01", "until": "2024-01-08"}
    observed = invoke_tool(
        server,
        "analyze",
        {"health_type": manifest, "field": "shr_level_pos", "group_by": "month", **window},
    )
    assert observed["ok"], observed
    distribution = _object(
        _object(_array(_object(_object(observed)["data"])["buckets"])[0])["category_distributions"]
    )["records"]
    assert _object(distribution)["rated_count"] == 6
    assert _object(distribution)["missing_count"] == _object(distribution)["unknown_count"] == 1
    assert [
        (_object(item)["label"], _object(item)["count"])
        for item in _array(_object(distribution)["categories"])
    ] == [
        ("Below personal range", 2),
        ("Within personal range", 2),
        ("Above personal range", 2),
    ]
    sql = invoke_tool(
        server,
        "query",
        {
            "sql": "SELECT shr_level_pos, shr_level_pos_category FROM com_samsung_shealth_vitals_daily_scalars ORDER BY day",
            "tables": [table],
            **window,
        },
    )
    assert sql["ok"], sql
    assert _array(_object(_object(sql)["data"])["rows"])[-2:] == [[-1, None], [21, None]]


def test_daily_cardio_load_is_indexed_by_its_own_timestamp(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.shealth.training_load.daily"
    table = "com_samsung_shealth_training_load_daily_scalars"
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
                            {"path": [field], "type": "long"}
                            for field in ("time", "recovery_time", "accumulated_training_load")
                        ]
                    }
                },
            }
        )
    )
    t = 1704067200000 + 12 * 3600000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "time": t,
                    "create_time": t + 86400000,
                    "recovery_time": 90,
                    "accumulated_training_load": 25,
                }
            }
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    window = {"since": "2024-01-01", "until": "2024-01-01"}

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return result["data"]

    found = _object(call("inventory", {"query": "Daily Cardio Load"}))["matches"]
    assert {_object(match)["field"] for match in _array(found)} == {
        "accumulated_training_load",
        "recovery_time",
        "time",
    }
    detail = call("inventory", {"manifest_id": manifest, "field": "recovery_time"})
    assert (
        _object(detail)["unit"] == "min"
        and _object(_object(detail)["measurement_form"])["time_field"] == "time"
    )
    result = call(
        "analyze", {"health_type": manifest, "field": "recovery_time", "group_by": "day", **window}
    )
    assert _object(_array(_object(result)["buckets"])[0])["mean"] == 90
    sql = call(
        "query",
        {
            "sql": "SELECT time_ms, recovery_time / 60.0 AS hours FROM com_samsung_shealth_training_load_daily_scalars",
            "tables": [table],
            **window,
        },
    )
    assert _object(sql)["rows"] == [[t, 1.5]]
    records = _object(
        call("read_records", {"manifest_id": manifest, "field": "recovery_time", **window})
    )["records"]
    assert records == [{"time": t, "recovery_time": 90}]


def test_multiple_numeric_fields_and_pagination(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    cache.upsert_documents(
        WEIGHT,
        [
            {
                "data": {
                    "datauuid": "b",
                    "start_time": 1700000000000,
                    "weight": 70,
                    "body_fat": 20.5,
                    "body_fat_mass": 14,
                    "device_weight": 42,
                    "weight_note": 123,
                    "private_weight": 999,
                    "weight_tags": 7,
                    "dynamic_active_time": 25,
                },
                "files": [],
            },
            {
                "data": {
                    "datauuid": "a",
                    "start_time": 1700000000000,
                    "weight": 71,
                    "body_fat": None,
                    "body_fat_mass": "unknown",
                },
                "files": [],
            },
            {
                "data": {
                    "datauuid": "c",
                    "start_time": 1700100000000,
                    "weight": 72,
                    "body_fat": 21,
                    "body_fat_mass": 15,
                },
                "files": [],
            },
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    args = {
        "manifest_id": "weight",
        "fields": ["weight", "body_fat", "body_fat_mass"],
        "since": "2023-11-14",
        "until": "2023-11-14",
        "limit": 1,
    }
    first = invoke_tool(server, "read_records", args)["data"]
    second = invoke_tool(server, "read_records", {**args, "offset": 1})["data"]
    assert _object(first)["next_offset"] == 1
    assert [_array(_object(first)["records"])[0], _array(_object(second)["records"])[0]] == [
        {"start_time": 1700000000000, "weight": 71, "body_fat": None, "body_fat_mass": None},
        {"start_time": 1700000000000, "weight": 70, "body_fat": 20.5, "body_fat_mass": 14},
    ]
    assert _object(
        _object(
            invoke_tool(
                server,
                "inventory",
                {
                    "manifest_id": WEIGHT,
                    "field": "body_fat_mass",
                },
            )
        )["data"]
    )["field_selection"]
    for field in (
        "device_weight",
        "weight_note",
        "private_weight",
        "weight_tags",
        "missing",
        "datauuid",
    ):
        assert not invoke_tool(server, "read_records", {"manifest_id": "weight", "field": field})[
            "ok"
        ]
    observed = invoke_tool(
        server, "read_records", {"manifest_id": "weight", "field": "dynamic_active_time"}
    )
    assert observed["ok"]
    detail = invoke_tool(
        server, "inventory", {"manifest_id": WEIGHT, "field": "dynamic_active_time"}
    )["data"]
    assert (
        _object(detail)["field_selection"]
        and _object(_object(detail)["read_records"])["reason"]
        == "Select this field in read_records"
    )
    for fields in ([], ["weight", "weight"], ["weight", 1]):
        assert not invoke_tool(server, "read_records", {"manifest_id": "weight", "fields": fields})[
            "ok"
        ]
    assert not invoke_tool(
        server, "read_records", {"manifest_id": "weight", "field": "weight", "fields": ["body_fat"]}
    )["ok"]
    default = _array(
        _object(
            _object(
                invoke_tool(
                    server,
                    "read_records",
                    {"manifest_id": "weight", "limit": 1},
                )
            )["data"]
        )["records"]
    )[0]
    assert _object(default)["datauuid"] == "[REDACTED]" and _object(default)["weight"] == 71


def test_other_measurement_streams(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    cases = {
        "com.samsung.health.sleep": {"sleep_duration": 100, "sleep_score": 88, "efficiency": 0.9},
        "com.samsung.shealth.step_daily_trend": {"count": 20, "distance": 10, "calorie": 5},
        "com.samsung.health.exercise": {
            "duration": 90,
            "distance": 15,
            "mean_heart_rate": 110,
            "mean_cadence": 160,
        },
        WEIGHT: {
            "height": 170,
            "muscle_mass": 25,
            "skeletal_muscle_mass": 22,
            "total_body_water": 30,
        },
    }
    for manifest, values in cases.items():
        cache.upsert_documents(
            manifest, [{"data": {"start_time": 1700000000000, **values}, "files": []}]
        )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    for manifest, values in cases.items():
        result = invoke_tool(
            server, "read_records", {"manifest_id": manifest, "fields": list(values)}
        )
        assert result["ok"], result
        assert _object(_object(result)["data"])["records"] == [
            {"start_time": 1700000000000, **values}
        ]


def test_declared_generic_rate_statistics_require_observed_numeric_values(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    seed_published_catalog(path)
    manifest = "com.samsung.health.respiratory_rate"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, ?, ?, ?)", (manifest, 1, 1, ""))
    cache.upsert_documents(
        manifest,
        [{"data": {"start_time": 1700000000000, "average": 15, "min": "unknown"}, "files": []}],
    )
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    manifest: {
                        "fields": [
                            {"path": [field], "type": "float"}
                            for field in ("average", "min", "max")
                        ]
                    }
                },
            }
        )
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    result = invoke_tool(server, "read_records", {"manifest_id": manifest, "field": "average"})
    assert result["ok"]
    assert _object(_object(result)["data"])["records"] == [
        {"start_time": 1700000000000, "average": 15}
    ]
    for field in ("min", "max", "private_average", "mean"):
        assert not invoke_tool(server, "read_records", {"manifest_id": manifest, "field": field})[
            "ok"
        ]
    declared: RegistrySchema = {"fields": [{"path": ["average"], "type": "float"}]}
    for other in (
        "com.samsung.health.private_rate",
        "com.samsung.health.profile",
        "other.foo_rate",
    ):
        assert field_selection_policy(other, "average", {other: declared}) == "invalid"
    assert (
        field_selection_policy(
            "com.samsung.health.example_rate",
            "average",
            {
                "com.samsung.health.example_rate": {
                    "fields": [{"path": ["average"], "type": "string"}]
                }
            },
        )
        == "invalid"
    )


def test_respiratory_outlier_flag_is_categorical(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.health.respiratory_rate"
    table = "com_samsung_health_respiratory_rate_scalars"
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, '')", (manifest,))
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "datauuid": str(i),
                    "start_time": 1704067200000 + i * 86400000,
                    "is_outlier": flag,
                }
            }
            for i, flag in enumerate((0, 1, 1))
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)
    window = {"since": "2024-01-01", "until": "2024-01-03"}
    result = invoke_tool(
        server,
        "analyze",
        {"health_type": manifest, "field": "is_outlier", "group_by": "month", **window},
    )
    assert result["ok"], result
    bucket = _array(_object(_object(result)["data"])["buckets"])[0]
    assert "mean" not in _object(bucket)
    categories = _object(_object(_object(bucket)["category_distributions"])["records"])[
        "categories"
    ]
    assert [(_object(item)["label"], _object(item)["count"]) for item in _array(categories)] == [
        ("not flagged", 1),
        ("outlier", 2),
    ]
    sql = invoke_tool(
        server,
        "query",
        {
            "sql": "SELECT is_outlier, is_outlier_category FROM com_samsung_health_respiratory_rate_scalars ORDER BY time_ms",
            "tables": [table],
            **window,
        },
    )
    assert sql["ok"], sql
    assert _object(_object(sql)["data"])["rows"] == [
        [0, "not flagged"],
        [1, "outlier"],
        [1, "outlier"],
    ]


def test_training_load_points_and_parent_values_are_queryable(tmp_path: pathlib.Path):
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    manifest = "com.samsung.shealth.training_load"
    table = "com_samsung_shealth_training_load_binning_data_points_time_in_millis"
    scalar_table = "com_samsung_shealth_training_load_scalars"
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
                            {"path": [field], "type": kind}
                            for field, kind in (
                                ("training_load", "float"),
                                ("recovery_time", "long"),
                                ("accumulated_training_load", "float"),
                            )
                        ]
                    }
                },
            }
        )
    )
    start = 1704067200000 - 3600000
    t = 1704067200000
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "start_time": start,
                    "end_time": t + 1200000,
                    "training_load": 1.25,
                    "recovery_time": 30,
                    "accumulated_training_load": 10.5,
                    "binning_data": [
                        {
                            "time_in_millis": t,
                            "training_load": 0.25,
                            "recovery_time": 20,
                            "accumulated_training_load": 9.5,
                        },
                        {
                            "time_in_millis": t + 1200000,
                            "training_load": 1.0,
                            "recovery_time": 30,
                            "accumulated_training_load": 10.5,
                        },
                    ],
                }
            }
        ],
    )
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return result["data"]

    window = {"since": "2024-01-01", "until": "2024-01-01"}
    for field, mean in (
        ("training_load", 0.625),
        ("recovery_time", 25),
        ("accumulated_training_load", 10),
    ):
        nested = "binning_data." + field
        detail = call("inventory", {"manifest_id": manifest, "field": nested})
        unit = "min" if field == "recovery_time" else None
        assert _object(detail)["unit"] == unit
        assert _object(detail)["unit_status"] == ("known" if unit else "unknown")
        assert _object(_object(detail)["measurement_form"])["time_field"] == "time_in_millis"
        result = call(
            "analyze", {"health_type": manifest, "field": nested, "group_by": "day", **window}
        )
        assert _object(_array(_object(result)["buckets"])[0])["count"] == 2
        assert _object(_array(_object(result)["buckets"])[0])["mean"] == mean
    result = call(
        "query",
        {
            "sql": "SELECT time_ms, training_load, recovery_time, accumulated_training_load FROM com_samsung_shealth_training_load_binning_data_points_time_in_millis ORDER BY time_ms",
            "tables": [table],
            **window,
        },
    )
    assert _object(result)["rows"] == [[t, 0.25, 20, 9.5], [t + 1200000, 1.0, 30, 10.5]]
    result = call(
        "query",
        {
            "sql": "SELECT time_ms, training_load, recovery_time, accumulated_training_load FROM com_samsung_shealth_training_load_scalars",
            "tables": [scalar_table],
            "since": "2023-12-31",
            "until": "2023-12-31",
        },
    )
    assert _object(result)["rows"] == [[start, 1.25, 30, 10.5]]
    parent = call(
        "analyze",
        {
            "health_type": manifest,
            "field": "recovery_time",
            "group_by": "day",
            "since": "2023-12-31",
            "until": "2023-12-31",
        },
    )
    assert (
        _object(parent)["unit"] == "min"
        and _object(_array(_object(parent)["buckets"])[0])["mean"] == 30
    )

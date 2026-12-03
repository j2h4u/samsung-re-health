import json
import pathlib
from collections.abc import Callable
from contextlib import closing

from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool
from samsung_health_cloud.metric_definitions import Registry, RegistryField


def _object_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError("expected an object")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise AssertionError("expected string object keys")
        result[key] = item
    return result


def _seed_food_cache(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    info = "com.samsung.health.food_info"
    intake = "com.samsung.health.food_intake"
    info_fields = [
        "calorie",
        "carbohydrate",
        "protein",
        "iron",
        "metric_serving_amount",
        "metric_serving_unit",
        "default_number_of_serving_unit",
    ]
    intake_fields = ["calorie", "amount", "unit", "meal_type"]
    with closing(cache._connect()) as db, db:
        db.executemany("INSERT INTO manifests VALUES (?, 1, 1, '')", [(info,), (intake,)])
    registry = path.parent / "metric-registry/registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "schemas": {
                    info: {
                        "fields": [
                            {"path": [f], "type": "text" if f == "metric_serving_unit" else "float"}
                            for f in info_fields
                        ]
                    },
                    intake: {
                        "fields": [
                            {
                                "path": [f],
                                "type": "text"
                                if f == "unit"
                                else "int"
                                if f == "meal_type"
                                else "float",
                            }
                            for f in intake_fields
                        ]
                    },
                },
            }
        )
    )
    t = 1704067200000
    cache.upsert_documents(
        info,
        [
            {
                "data": {
                    "datauuid": "i1",
                    "create_time": t,
                    "calorie": 0,
                    "carbohydrate": 0,
                    "protein": 2,
                    "iron": 5,
                    "metric_serving_amount": 100,
                    "metric_serving_unit": "g",
                    "default_number_of_serving_unit": 1,
                }
            },
            {
                "data": {
                    "datauuid": "i2",
                    "create_time": t,
                    "calorie": 3,
                    "metric_serving_amount": 20,
                    "metric_serving_unit": "private text",
                }
            },
        ],
    )
    cache.upsert_documents(
        intake,
        [
            {
                "data": {
                    "datauuid": "a1",
                    "start_time": t,
                    "calorie": 0,
                    "amount": 0,
                    "unit": "120002",
                    "meal_type": 100001,
                }
            },
            {
                "data": {
                    "datauuid": "a2",
                    "start_time": t,
                    "calorie": 1,
                    "amount": 2,
                    "unit": "120005",
                    "meal_type": 999999,
                }
            },
            {
                "data": {
                    "datauuid": "a3",
                    "start_time": t,
                    "calorie": 2,
                    "amount": None,
                    "unit": "private text",
                    "meal_type": None,
                }
            },
        ],
    )
    return path


def _check_intake_inventory(call: Callable[[str, dict[str, object]], dict[str, object]]) -> None:
    intake = "com.samsung.health.food_intake"
    table = "com_samsung_health_food_intake_scalars"
    intake_inventory = call("inventory", {"manifest_id": intake})
    sql_tables = intake_inventory["sql_tables"]
    assert isinstance(sql_tables, list)
    table_info = next(_object_dict(t) for t in sql_tables if _object_dict(t)["name"] == table)
    intake_columns = table_info["columns"]
    assert isinstance(intake_columns, list)
    unit_column = next(_object_dict(c) for c in intake_columns if _object_dict(c)["name"] == "unit")
    meaning = unit_column["meaning"]
    assert isinstance(meaning, str)
    assert "120005 millilitre" in meaning


def test_food_servings_and_meals_preserve_source_units(tmp_path: pathlib.Path):
    path = _seed_food_cache(tmp_path)
    info = "com.samsung.health.food_info"
    intake = "com.samsung.health.food_intake"
    server = create_mcp_server(HealthConfig(cache_path=path), allow_records=True)

    def call(tool: str, args: dict[str, object]):
        result = invoke_tool(server, tool, args)
        assert result["ok"], result
        return _object_dict(result["data"])

    for field, unit in (("calorie", "kcal"), ("protein", "g"), ("iron", "percent")):
        assert call("inventory", {"manifest_id": info, "field": field})["unit"] == unit
    window = {"since": "2024-01-01", "until": "2024-01-01"}
    info_table = "com_samsung_health_food_info_scalars"
    rows = call(
        "query",
        {
            "sql": "SELECT calorie, carbohydrate, metric_serving_amount, metric_serving_unit FROM com_samsung_health_food_info_scalars ORDER BY calorie",
            "tables": [info_table],
            **window,
        },
    )["rows"]
    assert isinstance(rows, list)
    assert rows == [[0, 0, 100, "g"], [3, None, 20, None]]
    table = "com_samsung_health_food_intake_scalars"
    _check_intake_inventory(call)
    rows = call(
        "query",
        {
            "sql": "SELECT calorie, amount, unit, meal_type, meal_type_category, meal_type_status FROM com_samsung_health_food_intake_scalars ORDER BY calorie",
            "tables": [table],
            **window,
        },
    )["rows"]
    assert isinstance(rows, list)
    assert rows == [
        [0, 0, "120002", 100001, "Breakfast", "rated"],
        [1, 2, "120005", 999999, None, "unknown"],
        [2, None, None, None, None, "missing"],
    ]
    for manifest, field in ((info, "metric_serving_amount"), (intake, "amount")):
        result = invoke_tool(
            server,
            "analyze",
            {"health_type": manifest, "field": field, "group_by": "day", **window},
        )
        assert not result["ok"]
    filtered = call(
        "query",
        {
            "sql": "SELECT meal_type, amount, unit FROM com_samsung_health_food_intake_scalars WHERE meal_type_category = 'Breakfast'",
            "tables": [table],
            **window,
        },
    )
    filtered_rows = filtered["rows"]
    assert isinstance(filtered_rows, list)
    assert filtered_rows == [[100001, 0, "120002"]]


def test_food_variable_unit_columns_cannot_be_selected_with_misleading_schema():
    from samsung_health_cloud.metric_definitions import field_selection_policy, metric_unit

    for manifest, field in (
        ("com.samsung.health.food_info", "metric_serving_amount"),
        ("com.samsung.health.food_intake", "amount"),
    ):
        item: RegistryField = {
            "path": [field],
            "type": "float",
            "attributes": {"unit": "g"},
        }
        schemas: Registry = {manifest: {"fields": [item]}}
        assert field_selection_policy(manifest, field, schemas) == "invalid"
        assert metric_unit(manifest, field, item) is None

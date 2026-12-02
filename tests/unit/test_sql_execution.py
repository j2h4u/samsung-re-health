import json
import time

import pytest

from samsung_health_cloud.exceptions import UsageError
from samsung_health_cloud.sql_execution import SqlTable, execute_sql


def run(sql: str, tables: dict[str, SqlTable] | None = None, seconds: float = 5):
    return execute_sql(sql, tables or {}, deadline=time.monotonic() + seconds)


def test_join_group_and_window():
    tables = {
        "activities": SqlTable(
            (("day", "TEXT"), ("steps", "INTEGER")), [("a", 2), ("a", 4), ("b", 8)]
        ),
        "days": SqlTable((("day", "TEXT"),), [("a",), ("b",)]),
    }
    assert run(
        "SELECT d.day, sum(a.steps), row_number() OVER (ORDER BY d.day) FROM days d JOIN activities a ON d.day=a.day GROUP BY d.day ORDER BY d.day",
        tables,
    ) == {
        "columns": ["day", "sum(a.steps)", "row_number() OVER (ORDER BY d.day)"],
        "rows": [["a", 6, 1], ["b", 8, 2]],
        "truncated": False,
    }


def test_json_inspection_and_table_functions():
    tables = {"data": SqlTable((("data", "TEXT"),), [(' {"items":[{"n":2},{"n":4}]}',)])}
    assert run(
        "SELECT json_valid(data), json_type(data, '$.items'), "
        "json_array_length(data, '$.items'), json_extract(data, '$.items[0].n') FROM data",
        tables,
    )["rows"] == [[1, "array", 2, 2]]
    assert run(
        "SELECT json_extract(j.value, '$.n') FROM data, json_each(data.data, '$.items') j",
        tables,
    )["rows"] == [[2], [4]]
    assert run(
        "SELECT j.value FROM data, json_tree(data.data) j WHERE j.key = 'n'",
        tables,
    )["rows"] == [[2], [4]]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM data",
        "SELECT 1; SELECT 2",
        "ATTACH DATABASE ':memory:' AS x",
        "PRAGMA database_list",
        "SELECT * FROM sqlite_master",
        "SELECT load_extension('secret')",
        "SELECT readfile('secret')",
        "WITH RECURSIVE x(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM x) SELECT * FROM x",
    ],
)
def test_rejects_unsafe_queries_before_consuming_rows(sql: str) -> None:
    rows = iter(lambda: pytest.fail("rows must not be consumed"), None)
    with pytest.raises(UsageError) as error:
        run(sql, {"data": SqlTable((("n", "INTEGER"),), rows)})
    assert "secret" not in str(error.value)


def test_result_is_bounded_and_reports_truncation():
    tables = {"data": SqlTable((("n", "INTEGER"),), ((i,) for i in range(101)))}
    result = run("SELECT n FROM data", tables)
    assert len(result["rows"]) == 100
    assert result["truncated"] is True
    assert len(json.dumps(result, ensure_ascii=False).encode()) <= 16384


def test_oversized_first_result_and_cell_are_rejected():
    with pytest.raises(UsageError):
        run("SELECT printf('%020000d', 1)")
    with pytest.raises(UsageError, match="oversized"):
        run("SELECT * FROM data", {"data": SqlTable((("x", "TEXT"),), [("x" * 16385,)])})
    with pytest.raises(UsageError, match="row exceeds"):
        run("SELECT a.x || a.x FROM data a", {"data": SqlTable((("x", "TEXT"),), [("x" * 9000,)])})


def test_large_raw_json_can_be_queried_without_expanding_response_limit():
    data = json.dumps({"value": 42, "payload": "x" * 70000})
    columns = (("data", "TEXT"),)
    table = SqlTable(columns, [(data,)], raw_json=True)
    assert run("SELECT json_extract(data, '$.value') FROM data", {"data": table})["rows"] == [[42]]
    with pytest.raises(UsageError, match="row exceeds"):
        run("SELECT data FROM data", {"data": table})
    with pytest.raises(UsageError, match="oversized"):
        run("SELECT 1 FROM data", {"data": SqlTable(columns, [(data,)])})
    with pytest.raises(UsageError, match="oversized"):
        run(
            "SELECT 1 FROM data",
            {"data": SqlTable(columns, [("x" * (16 * 1024 * 1024 + 1),)], raw_json=True)},
        )
    with pytest.raises(UsageError, match="oversized"):
        run(
            "SELECT 1 FROM data", {"data": SqlTable((("other", "TEXT"),), [(data,)], raw_json=True)}
        )


def test_source_budget_and_deadline():
    tables = {
        name: SqlTable((("x", "INTEGER"),), ((1,) for _ in range(175000))) for name in ("a", "b")
    }
    assert run("SELECT count(*) FROM a", tables, seconds=30)["rows"] == [[175000]]
    table = SqlTable((("x", "INTEGER"),), ((1,) for _ in range(350001)))
    with pytest.raises(UsageError, match="350000"):
        run("SELECT count(*) FROM data", {"data": table}, seconds=30)
    with pytest.raises(UsageError, match="time limit"):
        run("SELECT 1", seconds=-1)
    table = SqlTable((("x", "INTEGER"),), ((i,) for i in range(1000)))
    with pytest.raises(UsageError, match="time limit"):
        run("SELECT count(*) FROM data a, data b, data c", {"data": table}, seconds=0.1)


def test_identifiers_and_errors_do_not_leak_query_literals():
    with pytest.raises(UsageError):
        run("SELECT 1", {'bad"name': SqlTable((("x", "INTEGER"),), [])})
    with pytest.raises(UsageError) as error:
        run("SELECT 'private literal' FROM absent")
    assert "private literal" not in str(error.value)

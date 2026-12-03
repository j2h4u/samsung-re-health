from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from typing import NotRequired, TypedDict, cast

from .exceptions import UsageError
from .projection_limits import MAX_ROWS as _MAX_ROWS


@dataclass(frozen=True)
class SqlTable:
    columns: tuple[tuple[str, str], ...]
    rows: Iterable[tuple[object, ...]]
    raw_json: bool = False


class SqlResult(TypedDict):
    columns: list[str]
    rows: list[list[object]]
    truncated: bool
    timezone: NotRequired[str]
    unreadable_records: NotRequired[dict[str, int]]


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_FUNCTIONS = frozenset(
    [
        "abs",
        "avg",
        "ceil",
        "ceiling",
        "coalesce",
        "count",
        "date",
        "datetime",
        "dense_rank",
        "first_value",
        "floor",
        "ifnull",
        "json_array_length",
        "json_extract",
        "json_type",
        "json_valid",
        "julianday",
        "lag",
        "last_value",
        "lead",
        "length",
        "lower",
        "ltrim",
        "max",
        "min",
        "nth_value",
        "ntile",
        "nullif",
        "percent_rank",
        "rank",
        "replace",
        "round",
        "row_number",
        "rtrim",
        "strftime",
        "substr",
        "substring",
        "sum",
        "time",
        "total",
        "trim",
        "typeof",
        "unixepoch",
        "upper",
    ]
)
_MAX_SQL_BYTES = 4096
_MAX_RESULT_ROWS = 100
_MAX_RESULT_BYTES = 16 * 1024
_MAX_CELL_BYTES = 16 * 1024
_MAX_RAW_JSON_BYTES = 16 * 1024 * 1024


def _identifier(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name.lower().startswith("sqlite_"):
        raise UsageError("invalid SQL table or column name")
    return f'"{name}"'


def _query_result(db: sqlite3.Connection, sql: str, check_time: Callable[[], None]) -> SqlResult:
    cursor = db.execute(sql)
    columns = [column[0] for column in cursor.description]
    result: SqlResult = {"columns": columns, "rows": [], "truncated": False}
    for row in cast(Iterable[tuple[object, ...]], cursor):
        check_time()
        if any(isinstance(cell, bytes) for cell in row):
            raise UsageError("SQL results cannot contain binary values")
        result["rows"].append(list(row))
        if (
            len(result["rows"]) > _MAX_RESULT_ROWS
            or len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            > _MAX_RESULT_BYTES - 1
        ):
            result["rows"].pop()
            if not result["rows"]:
                raise UsageError("SQL result row exceeds the response size limit")
            result["truncated"] = True
            break
    check_time()
    if (
        len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        > _MAX_RESULT_BYTES
    ):
        raise UsageError("SQL result exceeds the response size limit")
    return result


def _create_tables(
    db: sqlite3.Connection, tables: Mapping[str, SqlTable], check_time: Callable[[], None]
) -> None:
    for name, table in tables.items():
        check_time()
        table_name = _identifier(name)
        if not table.columns:
            raise UsageError("SQL tables must have columns")
        columns: list[str] = []
        for column, kind in table.columns:
            if kind not in {"INTEGER", "REAL", "TEXT"}:
                raise UsageError("invalid SQL column type")
            columns.append(f"{_identifier(column)} {kind}")
        db.execute(f"CREATE TABLE {table_name} ({', '.join(columns)})")


def _insert_tables(
    db: sqlite3.Connection, tables: Mapping[str, SqlTable], check_time: Callable[[], None]
) -> None:
    count = 0

    def validated_rows(table: SqlTable) -> Iterable[tuple[object, ...]]:
        nonlocal count
        for row in table.rows:
            check_time()
            count += 1
            if count > _MAX_ROWS:
                raise UsageError(f"SQL source exceeds the {_MAX_ROWS} row limit")
            if any(
                isinstance(cell, (str, bytes))
                and len(cell.encode("utf-8") if isinstance(cell, str) else cell)
                > (
                    _MAX_RAW_JSON_BYTES
                    if table.raw_json and column[0] == "data"
                    else _MAX_CELL_BYTES
                )
                for column, cell in zip(table.columns, row, strict=True)
            ):
                raise UsageError("SQL source contains an oversized value")
            yield row

    for name, table in tables.items():
        placeholders = ", ".join("?" for _ in table.columns)
        # Validate the identifier and bind every value via executemany.
        statement = f"INSERT INTO {_identifier(name)} VALUES ({placeholders})"  # noqa: S608
        db.executemany(statement, validated_rows(table))


def _allowed_read(
    name: str | None, column: str | None, database: str | None, tables: Mapping[str, SqlTable]
) -> bool:
    return (
        database in {"main", None}
        and (database is not None or column == "")
        and (name in tables or name in {"json_each", "json_tree"})
    )


def _authorizer(
    tables: Mapping[str, SqlTable],
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    def authorize(
        action: int, arg1: str | None, arg2: str | None, database: str | None, _source: str | None
    ) -> int:
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and _allowed_read(arg1, arg2, database, tables):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and arg2 and arg2.lower() in _FUNCTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def execute_sql(sql: str, tables: Mapping[str, SqlTable], *, deadline: float) -> SqlResult:
    """Run a bounded read-only query over a fresh, isolated in-memory database."""
    if not isinstance(sql, str) or not sql.strip() or len(sql.encode("utf-8")) > _MAX_SQL_BYTES:
        raise UsageError("SQL must be non-empty and at most 4096 bytes")

    def check_time() -> None:
        if time.monotonic() >= deadline:
            raise UsageError("SQL query exceeded its time limit")

    check_time()
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            for limit, value in (
                (
                    sqlite3.SQLITE_LIMIT_LENGTH,
                    _MAX_RAW_JSON_BYTES + 2 * 1024 * 1024
                    if any(table.raw_json for table in tables.values())
                    else 65536,
                ),
                (sqlite3.SQLITE_LIMIT_SQL_LENGTH, 4096),
                (sqlite3.SQLITE_LIMIT_COLUMN, 100),
                (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100),
                (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 20),
                (sqlite3.SQLITE_LIMIT_ATTACHED, 0),
            ):
                db.setlimit(limit, value)
            _create_tables(db, tables, check_time)

            db.execute("PRAGMA query_only=ON")
            db.set_authorizer(_authorizer(tables))
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.execute("EXPLAIN " + sql).close()
            check_time()
            db.set_authorizer(None)
            db.set_progress_handler(None, 0)
            db.execute("PRAGMA query_only=OFF")

            _insert_tables(db, tables, check_time)

            db.execute("PRAGMA query_only=ON")
            db.set_authorizer(_authorizer(tables))
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            return _query_result(db, sql, check_time)
    except sqlite3.Error:
        if time.monotonic() >= deadline:
            raise UsageError("SQL query exceeded its time limit") from None
        raise UsageError("SQL query is invalid, unsupported, or exceeds a limit") from None
    except (OverflowError, ValueError, UnicodeError):
        raise UsageError("SQL input or result contains an unsupported value") from None

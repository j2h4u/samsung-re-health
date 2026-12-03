from __future__ import annotations

import time
from contextlib import ExitStack

from .cache import HealthCache
from .config import HealthConfig
from .exceptions import UsageError
from .filters import parse_instant_ms, parse_until_ms
from .projection_limits import DEADLINE_SECONDS
from .sql_datasets import DatasetRowsOptions, dataset_rows, sql_datasets
from .sql_execution import SqlResult, SqlTable, execute_sql

_MAX_SQL_BYTES = 4096
_MAX_TABLES = 4
_MAX_TABLE_NAME = 100
_MAX_INSTANT_LENGTH = 40


def _valid_tables(tables: list[str]) -> bool:
    return (
        isinstance(tables, list)
        and 1 <= len(tables) <= _MAX_TABLES
        and all(isinstance(name, str) and len(name) <= _MAX_TABLE_NAME for name in tables)
        and len(set(tables)) == len(tables)
    )


def _valid_instant(value: str) -> bool:
    return isinstance(value, str) and len(value) <= _MAX_INSTANT_LENGTH


def validate_request(sql: str, tables: list[str], since: str, until: str) -> None:
    try:
        valid_sql = (
            isinstance(sql, str)
            and bool(sql.strip())
            and len(sql.encode("utf-8")) <= _MAX_SQL_BYTES
        )
    except UnicodeError:
        valid_sql = False
    if not valid_sql:
        raise UsageError("SQL must be non-empty and at most 4096 bytes")
    if not _valid_tables(tables):
        raise UsageError("tables must contain 1 to 4 distinct table names")
    if not _valid_instant(since) or not _valid_instant(until):
        raise UsageError("since and until must be ISO-8601 dates or timestamps")


def query(
    config: HealthConfig, *, sql: str, tables: list[str], since: str, until: str
) -> SqlResult:
    deadline = time.monotonic() + DEADLINE_SECONDS
    validate_request(sql, tables, since, until)
    try:
        since_ms = parse_instant_ms(since, timezone=config.timezone)
        until_ms = parse_until_ms(until, timezone=config.timezone)
    except (ValueError, OverflowError, OSError) as exc:
        raise UsageError("since and until must be ISO-8601 dates or timestamps") from exc
    if since_ms > until_ms:
        raise UsageError("since must not be after until")

    cache = HealthCache(config.cache_path)
    unreadable: dict[str, int] = {}
    with ExitStack() as stack:
        with cache.publication_lock():
            datasets = sql_datasets(cache, config.cache_path)
            if any(name not in datasets for name in tables):
                raise UsageError(
                    "unknown SQL table; use inventory with a manifest ID to list its tables"
                )
            selected = tuple(datasets[name] for name in tables)
            rows = stack.enter_context(
                dataset_rows(
                    cache,
                    selected,
                    DatasetRowsOptions(
                        since_ms=since_ms,
                        until_ms=until_ms,
                        timezone=config.timezone,
                        deadline=deadline,
                        unreadable=unreadable,
                        ages_dataset=datasets.get(
                            "com_samsung_health_advanced_glycation_endproduct_scalars"
                        ),
                    ),
                )
            )
        result = execute_sql(
            sql,
            {
                name: SqlTable(
                    tuple((c.name, c.sql_type) for c in datasets[name].columns),
                    rows[name],
                    raw_json=datasets[name].source == "raw_record",
                )
                for name in tables
            },
            deadline=deadline,
        )
    result["timezone"] = str(config.timezone)
    if unreadable:
        result["unreadable_records"] = unreadable
    return result

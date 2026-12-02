from __future__ import annotations

import time
from contextlib import ExitStack

from .cache import HealthCache
from .config import HealthConfig
from .exceptions import UsageError
from .filters import parse_instant_ms, parse_until_ms
from .projection_limits import DEADLINE_SECONDS
from .sql_datasets import dataset_rows, sql_datasets
from .sql_execution import SqlTable, execute_sql


def validate_request(sql: str, tables: list[str], since: str, until: str) -> None:
    try:
        valid_sql = isinstance(sql, str) and bool(sql.strip()) and len(sql.encode("utf-8")) <= 4096
    except UnicodeError:
        valid_sql = False
    if not valid_sql:
        raise UsageError("SQL must be non-empty and at most 4096 bytes")
    if (
        not isinstance(tables, list)
        or not 1 <= len(tables) <= 4
        or any(not isinstance(name, str) or len(name) > 100 for name in tables)
        or len(set(tables)) != len(tables)
    ):
        raise UsageError("tables must contain 1 to 4 distinct table names")
    if (
        not isinstance(since, str)
        or not isinstance(until, str)
        or len(since) > 40
        or len(until) > 40
    ):
        raise UsageError("since and until must be ISO-8601 dates or timestamps")


def query(config: HealthConfig, *, sql: str, tables: list[str], since: str, until: str) -> dict:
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
                    since_ms=since_ms,
                    until_ms=until_ms,
                    timezone=config.timezone,
                    deadline=deadline,
                    unreadable=unreadable,
                    ages_dataset=datasets.get(
                        "com_samsung_health_advanced_glycation_endproduct_scalars"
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

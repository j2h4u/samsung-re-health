"""Opt-in, local operational events without health records or request payloads."""

import argparse
import json
import os
import re
import sqlite3
import sys
import uuid
from collections.abc import Iterator, Mapping
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

_MAX_SETTING = 1_000_000
_MAX_MANIFEST_LENGTH = 120

_COMPONENTS = {"mcp", "sync", "catalog", "registry"}
_EVENTS = {
    "started",
    "finished",
    "tool_call",
    "refresh_requested",
    "refresh_queued",
    "stream_started",
    "stream_finished",
    "retry",
    "budget_exhausted",
}
_OUTCOMES = {"ok", "error", "cancelled", "skipped", "partial", "accepted", "rejected"}
_TOOLS = {
    "status",
    "types",
    "inventory",
    "analyze",
    "summary",
    "sync_status",
    "query",
    "read_records",
    "sync",
}
_ENUM_FIELDS = {"tool": _TOOLS, "group_by": {"day", "week", "month", "year"}}
_COUNTS = {
    "documents_received",
    "documents_written",
    "documents_pruned",
    "bytes_downloaded",
    "retries",
    "read_ms",
    "compute_ms",
    "records_processed",
    "streams_ok",
    "streams_failed",
    "schemas_updated",
    "schemas_checked",
}
_MANIFEST = re.compile(r"com\.samsung\.(?:shealth|health)\.[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\Z")
_ERROR = re.compile(r"[A-Z][A-Za-z0-9]{0,63}\Z")
_RUN = re.compile(r"[0-9a-f]{32}\Z")


def configured() -> bool:
    return bool(os.environ.get("SAMSUNG_HEALTH_JOURNAL_PATH"))


def new_run_id() -> str:
    return uuid.uuid4().hex


def _positive_setting(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
        return value if 0 < value <= _MAX_SETTING else default
    except ValueError:
        return default


def _valid_field(key: str, value: object) -> bool:
    if key in _COUNTS:
        return type(value) is int and 0 <= value <= 2**63 - 1
    if key == "changed":
        return type(value) is bool
    if key in _ENUM_FIELDS:
        return isinstance(value, str) and value in _ENUM_FIELDS[key]
    if key in {"manifest_id", "error_kind"}:
        if not isinstance(value, str):
            return False
        return (
            len(value) <= _MAX_MANIFEST_LENGTH and bool(_MANIFEST.fullmatch(value))
            if key == "manifest_id"
            else bool(_ERROR.fullmatch(value))
        )
    return False


def _valid_fields(fields: dict[str, object]) -> bool:
    return all(_valid_field(key, value) for key, value in fields.items())


def _valid_event_identity(
    component: str, event: str, run_id: str | None, outcome: str | None
) -> bool:
    return (
        isinstance(component, str)
        and component in _COMPONENTS
        and isinstance(event, str)
        and event in _EVENTS
        and (run_id is None or (isinstance(run_id, str) and bool(_RUN.fullmatch(run_id))))
        and (outcome is None or (isinstance(outcome, str) and outcome in _OUTCOMES))
    )


def _valid_duration(duration_ms: int | None) -> bool:
    return duration_ms is None or (type(duration_ms) is int and 0 <= duration_ms <= 2**63 - 1)


def emit(
    component: str,
    event: str,
    *,
    run_id: str | None = None,
    outcome: str | None = None,
    duration_ms: int | None = None,
    **fields: object,
) -> None:
    path = os.environ.get("SAMSUNG_HEALTH_JOURNAL_PATH")
    if not path:
        return
    if not _valid_event_identity(component, event, run_id, outcome):
        return
    if not _valid_duration(duration_ms) or not _valid_fields(fields):
        return
    now = datetime.now(UTC)
    max_age = min(_positive_setting("SAMSUNG_HEALTH_JOURNAL_MAX_AGE_DAYS", 14), 365_000)
    max_rows = _positive_setting("SAMSUNG_HEALTH_JOURNAL_MAX_ROWS", 50_000)
    try:
        with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, component TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT, outcome TEXT, duration_ms INTEGER, fields TEXT NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS events_timestamp ON events(timestamp, id)")
            db.execute(
                "INSERT INTO events(timestamp, component, event, run_id, outcome, duration_ms, fields) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    now.isoformat(),
                    component,
                    event,
                    run_id,
                    outcome,
                    duration_ms,
                    json.dumps(fields, separators=(",", ":")),
                ),
            )
            db.execute(
                "DELETE FROM events WHERE timestamp < ?",
                ((now - timedelta(days=max_age)).isoformat(),),
            )
            db.execute(
                "DELETE FROM events WHERE (timestamp, id) < (SELECT timestamp, id FROM events ORDER BY timestamp DESC, id DESC LIMIT 1 OFFSET ?)",
                (max_rows - 1,),
            )
    except (OSError, sqlite3.Error, OverflowError):
        return


def _timestamp(value: str) -> str:
    try:
        if "Z" in value[:-1]:
            raise ValueError("embedded Z is invalid")
        if value.endswith("Z"):
            try:
                day = date.fromisoformat(value[:-1])
            except ValueError:
                pass
            else:
                return datetime.combine(day, datetime.min.time(), tzinfo=UTC).isoformat()
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError("expected an ISO timestamp") from exc


class _JournalArgs(argparse.Namespace):
    since: str | None
    until: str | None
    component: str | None
    event: str | None
    tool: str | None
    outcome: str | None
    min_duration_ms: int | None
    limit: int


def _search_filters(args: _JournalArgs, cutoff: str) -> tuple[list[str], list[str | int]]:
    clauses: list[str] = ["timestamp >= ?"]
    params: list[str | int] = [cutoff]
    for column, operator, value in (
        ("timestamp", ">=", args.since),
        ("timestamp", "<=", args.until),
        ("component", "=", args.component),
        ("event", "=", args.event),
        ("outcome", "=", args.outcome),
        ("duration_ms", ">=", args.min_duration_ms),
    ):
        if value is not None:
            clauses.append(f"{column} {operator} ?")
            params.append(value)
    if args.tool:
        clauses.append("json_extract(fields, '$.tool') = ?")
        params.append(args.tool)
    params.append(args.limit)
    return clauses, params


def main() -> int:
    parser = argparse.ArgumentParser(description="Search the local operational journal")
    parser.add_argument("--since", type=_timestamp)
    parser.add_argument("--until", type=_timestamp)
    parser.add_argument("--component", choices=sorted(_COMPONENTS))
    parser.add_argument("--event", choices=sorted(_EVENTS))
    parser.add_argument("--tool", choices=sorted(_TOOLS))
    parser.add_argument("--outcome", choices=sorted(_OUTCOMES))
    parser.add_argument("--min-duration-ms", type=int)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(namespace=_JournalArgs())
    if args.limit < 1 or (args.min_duration_ms is not None and args.min_duration_ms < 0):
        parser.error("limit must be positive and duration must be nonnegative")
    path = os.environ.get("SAMSUNG_HEALTH_JOURNAL_PATH")
    if not path or not Path(path).is_file():
        return 0
    cutoff = (
        datetime.now(UTC)
        - timedelta(days=min(_positive_setting("SAMSUNG_HEALTH_JOURNAL_MAX_AGE_DAYS", 14), 365_000))
    ).isoformat()
    clauses, params = _search_filters(args, cutoff)
    try:
        with closing(
            sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=0.1)
        ) as db:
            db.row_factory = sqlite3.Row
            query = "SELECT timestamp, component, event, run_id, outcome, duration_ms, fields FROM events"
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            rows = cast(
                "Iterator[sqlite3.Row]",
                iter(db.execute(query + " ORDER BY timestamp DESC, id DESC LIMIT ?", params)),
            )
            for row in rows:
                result = dict(cast("Mapping[str, object]", row))
                fields = cast("str", result.pop("fields"))
                result.update(cast("dict[str, object]", json.loads(fields)))
                print(json.dumps(result, separators=(",", ":")))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Cannot read operational journal: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

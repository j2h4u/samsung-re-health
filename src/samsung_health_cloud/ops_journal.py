"""Opt-in, local operational events without health records or request payloads."""

import argparse
import json
import os
import re
import sqlite3
import sys
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
        return value if 0 < value <= 1_000_000 else default
    except ValueError:
        return default


def _valid_fields(fields: dict) -> bool:
    for key, value in fields.items():
        if key in _COUNTS:
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                return False
        elif key == "changed":
            if type(value) is not bool:
                return False
        elif key == "tool":
            if not isinstance(value, str) or value not in _TOOLS:
                return False
        elif key == "group_by":
            if not isinstance(value, str) or value not in {"day", "week", "month", "year"}:
                return False
        elif key == "manifest_id":
            if not isinstance(value, str) or len(value) > 120 or not _MANIFEST.fullmatch(value):
                return False
        elif key == "error_kind":
            if not isinstance(value, str) or not _ERROR.fullmatch(value):
                return False
        else:
            return False
    return True


def emit(
    component: str,
    event: str,
    *,
    run_id: str | None = None,
    outcome: str | None = None,
    duration_ms: int | None = None,
    **fields,
) -> None:
    path = os.environ.get("SAMSUNG_HEALTH_JOURNAL_PATH")
    if not path:
        return
    if (
        not isinstance(component, str)
        or component not in _COMPONENTS
        or not isinstance(event, str)
        or event not in _EVENTS
        or (run_id is not None and (not isinstance(run_id, str) or not _RUN.fullmatch(run_id)))
        or (outcome is not None and (not isinstance(outcome, str) or outcome not in _OUTCOMES))
        or (
            duration_ms is not None
            and (type(duration_ms) is not int or not 0 <= duration_ms <= 2**63 - 1)
        )
        or not _valid_fields(fields)
    ):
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
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError("expected an ISO timestamp") from exc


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
    args = parser.parse_args()
    if args.limit < 1 or (args.min_duration_ms is not None and args.min_duration_ms < 0):
        parser.error("limit must be positive and duration must be nonnegative")
    path = os.environ.get("SAMSUNG_HEALTH_JOURNAL_PATH")
    if not path or not Path(path).is_file():
        return 0
    cutoff = (
        datetime.now(UTC)
        - timedelta(days=min(_positive_setting("SAMSUNG_HEALTH_JOURNAL_MAX_AGE_DAYS", 14), 365_000))
    ).isoformat()
    clauses, params = ["timestamp >= ?"], [cutoff]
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
    try:
        with closing(
            sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=0.1)
        ) as db:
            db.row_factory = sqlite3.Row
            query = "SELECT timestamp, component, event, run_id, outcome, duration_ms, fields FROM events"
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            for row in db.execute(query + " ORDER BY timestamp DESC, id DESC LIMIT ?", params):
                result = dict(row)
                result.update(json.loads(result.pop("fields")))
                print(json.dumps(result, separators=(",", ":")))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Cannot read operational journal: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

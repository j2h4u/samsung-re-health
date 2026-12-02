from __future__ import annotations

import math
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

ISO_DATE_LENGTH = 10


def parse_instant_ms(value: str, *, timezone: str | ZoneInfo = "UTC") -> int:
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        instant = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("time filters must use ISO-8601") from exc
    if instant.tzinfo is None:
        tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
        instant = instant.replace(tzinfo=tz)
    return int(instant.timestamp() * 1000)


def parse_until_ms(value: str, *, timezone: str | ZoneInfo = "UTC") -> int:
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    if len(value) == ISO_DATE_LENGTH:
        try:
            end_of_day = (
                datetime.fromisoformat(value) + timedelta(days=1) - timedelta(milliseconds=1)
            )
        except ValueError as exc:
            raise ValueError("time filters must use ISO-8601") from exc
        return int(end_of_day.replace(tzinfo=tz).timestamp() * 1000)
    return parse_instant_ms(value, timezone=tz)


def _number(value: object) -> int | float | None:
    number: int | float | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = value
    elif isinstance(value, str) and value.strip():
        try:
            number = float(value)
        except ValueError:
            number = None
    if number is not None and not math.isfinite(number):
        raise ValueError("timestamps must be finite")
    return number


def _record_interval(record: dict[str, object]) -> tuple[int | float, int | float]:
    data = record.get("data") if isinstance(record, dict) else None
    if not isinstance(data, dict):
        raise ValueError("filtered record is missing a timestamp")
    data = cast(dict[str, object], data)
    start = _number(data.get("start_time"))
    if start is None:
        start = _number(data.get("create_time"))
    if start is None:
        start = _number(data.get("update_time"))
    end = _number(data.get("end_time"))
    if end is None:
        end = start
    if start is None or end is None:
        raise ValueError("filtered record is missing a timestamp")
    if start > end:
        raise ValueError("record has an inverted time interval")
    return start, end


def _overlaps(start: int | float, end: int | float, since: int | None, until: int | None) -> bool:
    return (since is None or end >= since) and (until is None or start <= until)


def filter_records(
    records: Iterable[dict[str, object]],
    *,
    since_ms: int | None = None,
    until_ms: int | None = None,
) -> Iterator[dict[str, object]]:
    if since_ms is not None and until_ms is not None and since_ms > until_ms:
        raise ValueError("since must not be after until")
    for record in records:
        if since_ms is None and until_ms is None:
            yield record
            continue
        start, end = _record_interval(record)
        if _overlaps(start, end, since_ms, until_ms):
            yield record

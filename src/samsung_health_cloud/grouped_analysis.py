from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from .exceptions import UsageError


def utc_date_bounds(since_ms, until_ms, timezone):
    """Convert local calendar bounds to inclusive UTC date-label keys."""
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    first = datetime.fromtimestamp(since_ms / 1000, tz).date()
    last = datetime.fromtimestamp(until_ms / 1000, tz).date()
    start = int(datetime.combine(first, time.min, UTC).timestamp() * 1000)
    end = int(datetime.combine(last + timedelta(days=1), time.min, UTC).timestamp() * 1000) - 1
    return start, end


def grouped_analysis(measurements, *, since_ms, until_ms, group_by, timezone, include_total=False):
    """Aggregate finite measurements into local calendar buckets."""
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    first = datetime.fromtimestamp(since_ms / 1000, tz).date()
    last = datetime.fromtimestamp(until_ms / 1000, tz).date()
    first_day = first
    if group_by == "week":
        first -= timedelta(days=first.weekday())
    elif group_by == "month":
        first = first.replace(day=1)
    elif group_by == "year":
        first = first.replace(month=1, day=1)

    starts = []
    current = first
    while current <= last:
        starts.append(current)
        if len(starts) > 100:
            raise UsageError("more than 100 buckets; choose a larger group_by or narrower range")
        if group_by == "day":
            current += timedelta(days=1)
        elif group_by == "week":
            current += timedelta(days=7)
        elif group_by == "month":
            current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            current = current.replace(year=current.year + 1)
    starts.append(current)
    indices = {start: index for index, start in enumerate(starts[:-1])}
    totals = [[0, Decimal(0), None, None, 0] for _ in starts[:-1]]
    for instant, value in measurements:
        if isinstance(instant, date):
            if not first_day <= instant <= last:
                continue
            day = instant
        else:
            if not since_ms <= instant <= until_ms:
                continue
            day = datetime.fromtimestamp(instant / 1000, tz).date()
        if group_by == "week":
            day -= timedelta(days=day.weekday())
        elif group_by == "month":
            day = day.replace(day=1)
        elif group_by == "year":
            day = day.replace(month=1, day=1)
        index = indices[day]
        bucket = totals[index]
        bucket[4] += 1
        if value is None:
            continue
        number = Decimal(str(value))
        if not number.is_finite():
            continue
        bucket[0] += 1
        bucket[1] += number
        bucket[2] = number if bucket[2] is None else min(bucket[2], number)
        bucket[3] = number if bucket[3] is None else max(bucket[3], number)
    return [
        {
            "start": datetime.combine(start, time.min, tz).isoformat(),
            "end_exclusive": datetime.combine(end, time.min, tz).isoformat(),
            "count": count,
            "mean": float(total / count) if count else None,
            "min": float(low) if count else None,
            "max": float(high) if count else None,
            **({"total_count": total_count} if include_total else {}),
        }
        for start, end, (count, total, low, high, total_count) in zip(
            starts, starts[1:], totals, strict=False
        )
    ]

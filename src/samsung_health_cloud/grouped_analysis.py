from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import NamedTuple, NotRequired, Protocol, TypedDict, Unpack
from zoneinfo import ZoneInfo

from .exceptions import UsageError

MAX_BUCKETS = 100
Measurement = tuple[date | int, object]
CategoryCounts = Counter[tuple[str, str | None]]


class Scale(Protocol):
    @property
    def labels(self) -> dict[int, str]: ...


class CategoryObservation(NamedTuple):
    scope: str
    label: str | None
    status: str


class GroupOptions(TypedDict):
    since_ms: int
    until_ms: int
    group_by: str
    timezone: str | ZoneInfo
    include_total: NotRequired[bool]
    category_scales: NotRequired[Mapping[str, Scale] | None]
    include_numeric: NotRequired[bool]


@dataclass
class Bucket:
    count: int = 0
    total: Decimal = Decimal(0)
    low: Decimal | None = None
    high: Decimal | None = None
    total_count: int = 0

    def add(self, value: object) -> None:
        self.total_count += 1
        if value is None:
            return
        number = Decimal(str(value))
        if not number.is_finite():
            return
        self.count += 1
        self.total += number
        self.low = number if self.low is None else min(self.low, number)
        self.high = number if self.high is None else max(self.high, number)


def _distribution(scale: Scale, counts: CategoryCounts) -> dict[str, object]:
    labels = tuple(dict.fromkeys(scale.labels.values()))
    rated = sum(counts["rated", label] for label in labels)
    return {
        "rated_count": rated,
        "total_count": sum(counts.values()),
        "missing_count": counts["missing", None],
        "unknown_count": counts["unknown", None],
        "invalid_count": counts["invalid", None],
        "categories": [
            {
                "label": label,
                "count": counts["rated", label],
                "share": counts["rated", label] / rated if rated else None,
            }
            for label in labels
        ],
    }


def utc_date_bounds(since_ms: int, until_ms: int, timezone: str | ZoneInfo) -> tuple[int, int]:
    """Convert local calendar bounds to inclusive UTC date-label keys."""
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    first = datetime.fromtimestamp(since_ms / 1000, tz).date()
    last = datetime.fromtimestamp(until_ms / 1000, tz).date()
    start = int(datetime.combine(first, time.min, UTC).timestamp() * 1000)
    end = int(datetime.combine(last + timedelta(days=1), time.min, UTC).timestamp() * 1000) - 1
    return start, end


def _aligned(day: date, group_by: str) -> date:
    if group_by == "week":
        return day - timedelta(days=day.weekday())
    if group_by == "month":
        return day.replace(day=1)
    if group_by == "year":
        return day.replace(month=1, day=1)
    return day


def _bucket_starts(
    since_ms: int, until_ms: int, group_by: str, tz: ZoneInfo
) -> tuple[date, date, list[date]]:
    first = datetime.fromtimestamp(since_ms / 1000, tz).date()
    last = datetime.fromtimestamp(until_ms / 1000, tz).date()
    starts: list[date] = []
    current = _aligned(first, group_by)
    while current <= last:
        starts.append(current)
        if len(starts) > MAX_BUCKETS:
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
    return first, last, starts


@dataclass(frozen=True)
class BucketRange:
    first: date
    last: date
    starts: list[date]
    since_ms: int
    until_ms: int
    group_by: str
    tz: ZoneInfo

    def day(self, instant: date | int) -> date | None:
        if isinstance(instant, date):
            return instant if self.first <= instant <= self.last else None
        if not self.since_ms <= instant <= self.until_ms:
            return None
        return datetime.fromtimestamp(instant / 1000, self.tz).date()


def _collect_buckets(
    measurements: Iterable[Measurement], bounds: BucketRange, scopes: Iterable[str]
) -> tuple[list[Bucket], list[dict[str, CategoryCounts]]]:
    indices = {start: index for index, start in enumerate(bounds.starts[:-1])}
    totals = [Bucket() for _ in bounds.starts[:-1]]
    distributions: list[dict[str, CategoryCounts]] = [
        {scope: Counter() for scope in scopes} for _ in bounds.starts[:-1]
    ]
    for instant, value in measurements:
        day = bounds.day(instant)
        if day is None:
            continue
        index = indices[_aligned(day, bounds.group_by)]
        if isinstance(value, CategoryObservation):
            distributions[index][value.scope][value.status, value.label] += 1
        else:
            totals[index].add(value)
    return totals, distributions


def _numeric_summary(bucket: Bucket) -> dict[str, object]:
    return {
        "count": bucket.count,
        "mean": float(bucket.total / bucket.count) if bucket.count else None,
        "min": float(bucket.low) if bucket.low is not None else None,
        "max": float(bucket.high) if bucket.high is not None else None,
    }


def grouped_analysis(
    measurements: Iterable[Measurement], **options: Unpack[GroupOptions]
) -> list[dict[str, object]]:
    """Aggregate finite measurements into local calendar buckets."""
    since_ms, until_ms, group_by = options["since_ms"], options["until_ms"], options["group_by"]
    timezone = options["timezone"]
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    scales = options.get("category_scales") or {}
    first, last, starts = _bucket_starts(since_ms, until_ms, group_by, tz)
    bounds = BucketRange(first, last, starts, since_ms, until_ms, group_by, tz)
    totals, distributions = _collect_buckets(measurements, bounds, scales)
    result: list[dict[str, object]] = []
    for start, end, bucket, by_scope in zip(
        starts, starts[1:], totals, distributions, strict=False
    ):
        item: dict[str, object] = {
            "start": datetime.combine(start, time.min, tz).isoformat(),
            "end_exclusive": datetime.combine(end, time.min, tz).isoformat(),
        }
        if options.get("include_numeric", True):
            item.update(_numeric_summary(bucket))
        if options.get("include_total", False):
            item["total_count"] = bucket.total_count
        if scales:
            item["category_distributions"] = {
                scope: _distribution(scale, by_scope[scope]) for scope, scale in scales.items()
            }
        result.append(item)
    return result

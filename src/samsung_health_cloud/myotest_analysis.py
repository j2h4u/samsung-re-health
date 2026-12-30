"""Bounded calendar analysis of the shared Myotest projection."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from datetime import date
from typing import TYPE_CHECKING, NotRequired, TypedDict, Unpack, cast
from zoneinfo import ZoneInfo

from .exceptions import SamsungHealthCloudError, UsageError
from .grouped_analysis import CategoryObservation, grouped_analysis
from .metric_forms import EXERCISE
from .myotest_source import iter_myotest_workouts
from .projection_limits import DEADLINE_SECONDS, MAX_BYTES, MAX_DOCUMENTS, MAX_ROWS, document_budget
from .samsung_field_dictionary import CATEGORY_SCALES, MYOTEST_OVERALL, MYOTEST_SCORE

if TYPE_CHECKING:
    from .cache import HealthCache
    from .cache_snapshot import ProjectionSnapshot
    from .samsung_field_dictionary import CategoryScale


class MyotestOptions(TypedDict):
    field: str
    data_type: str
    unit: str | None
    since_ms: int
    until_ms: int
    group_by: str
    timezone: str | ZoneInfo
    workouts_only: NotRequired[bool]


def _projected_measurements(
    snapshot: ProjectionSnapshot,
    options: MyotestOptions,
    check_document: Callable[[int], None],
    on_unreadable: Callable[[], None],
    deadline: float,
) -> Iterator[tuple[date | int, object]]:
    rows = 0
    for _, start, points, summaries, _ in iter_myotest_workouts(
        snapshot,
        since_ms=options["since_ms"],
        until_ms=options["until_ms"],
        check_document=check_document,
        on_unreadable=on_unreadable,
    ):
        if time.monotonic() >= deadline:
            raise SamsungHealthCloudError("SQL projection deadline exceeded")
        for point in () if options.get("workouts_only", False) else points:
            if time.monotonic() >= deadline:
                raise SamsungHealthCloudError("SQL projection deadline exceeded")
            rows += 1
            if rows > MAX_ROWS:
                raise UsageError(f"SQL source exceeds the {MAX_ROWS} row limit")
            if point.data_type == options["data_type"]:
                yield start, point.normalized_value
                yield start, CategoryObservation("points", point.score_category, point.score_status)
        for summary in summaries:
            if summary.data_type == options["data_type"]:
                yield (
                    start,
                    CategoryObservation(
                        "workouts", summary.overall_category, summary.overall_status
                    ),
                )


def analyze_myotest(cache: HealthCache, **options: Unpack[MyotestOptions]) -> dict[str, object]:
    field, unit = options["field"], options["unit"]
    since_ms, until_ms = options["since_ms"], options["until_ms"]
    group_by, timezone = options["group_by"], options["timezone"]
    workouts_only = options.get("workouts_only", False)
    deadline = time.monotonic() + DEADLINE_SECONDS
    unreadable = 0
    scales = {"workouts": cast("CategoryScale", CATEGORY_SCALES[EXERCISE, MYOTEST_OVERALL])}
    if not workouts_only:
        scales["points"] = cast("CategoryScale", CATEGORY_SCALES[EXERCISE, MYOTEST_SCORE])

    def measurements() -> Iterator[tuple[date | int, object]]:
        nonlocal unreadable
        check_document = document_budget(
            deadline=deadline, max_documents=MAX_DOCUMENTS, max_bytes=MAX_BYTES
        )

        def on_unreadable() -> None:
            nonlocal unreadable
            unreadable += 1

        try:
            with cache.projection_snapshot(deadline=deadline, timeout=1) as snapshot:
                yield from _projected_measurements(
                    snapshot, options, check_document, on_unreadable, deadline
                )
        except sqlite3.OperationalError as exc:
            if time.monotonic() >= deadline:
                raise SamsungHealthCloudError("SQL projection deadline exceeded") from exc
            raise

    buckets = grouped_analysis(
        measurements(),
        since_ms=since_ms,
        until_ms=until_ms,
        group_by=group_by,
        timezone=timezone,
        include_total=not workouts_only,
        category_scales=scales,
        include_numeric=not workouts_only,
    )
    if time.monotonic() >= deadline:
        raise SamsungHealthCloudError("SQL projection deadline exceeded")
    return {
        "field": field,
        "unit": None if workouts_only else unit,
        "unit_status": "not_applicable" if workouts_only else "known",
        "buckets": buckets,
        "category_scales": {scope: scale.describe() for scope, scale in scales.items()},
        "unreadable_records": unreadable,
    }

"""Request routing and cache-backed selection for health analysis."""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict, Unpack, cast
from zoneinfo import ZoneInfo

from .analysis_engine import MAX_MS, period_bounds
from .analysis_measurements import observations
from .exceptions import UsageError
from .filters import parse_instant_ms, parse_until_ms
from .grouped_analysis import grouped_analysis, utc_date_bounds
from .metric_definitions import (
    field_selection_policy,
    load_registry,
    metric_unit,
    metric_unit_status,
)
from .metric_forms import (
    UnreadableMeasurementPayloadError,
    metric_form,
)
from .samsung_field_dictionary import CATEGORY_SCALES, AgesScale, ScoreCategoryScale
from .semantics import SCALAR_MISSING_VALUES
from .universal import resolve_manifest

if TYPE_CHECKING:
    from .analysis_engine import HealthAnalysisEngine
    from .analytics import HealthAnalytics
    from .cache import HealthCache
    from .grouped_analysis import Scale
    from .metric_definitions import Registry
    from .metric_forms import MetricForm
    from .models import ManifestInfo
    from .samsung_field_dictionary import CategoryScale


class AnalysisConfig(Protocol):
    @property
    def timezone(self) -> ZoneInfo: ...


class GroupedConfig(AnalysisConfig, Protocol):
    @property
    def cache_path(self) -> Path: ...


class Catalog(Protocol):
    def load(self) -> list[ManifestInfo]: ...


class AnalysisOptions(TypedDict):
    period: str | None
    latest: bool
    since: str | None
    until: str | None
    all_history: bool
    compare: str | None
    today: NotRequired[date | None]
    specialized: NotRequired[bool]
    group_by: NotRequired[str | None]
    field: NotRequired[str | None]
    _stats: NotRequired[dict[str, int] | None]


def daily_analysis(analytics: HealthAnalytics, command: str, day: date) -> dict[str, object]:
    if command == "steps":
        return analytics.steps(day)
    if command == "sleep":
        return analytics.sleep(day)
    if command == "heart-rate":
        return analytics.heart_rate(day)
    if command == "weight":
        return analytics.latest_weight(until=day)
    if command == "summary":
        return analytics.summary(day)
    raise ValueError(f"unknown report command: {command}")


# The adapter preserves the CLI and SDK request options at their shared boundary.
def analyze_request(
    cache: HealthCache,
    engine: HealthAnalysisEngine,
    catalog_store: Catalog,
    config: AnalysisConfig,
    health_type: str,
    **options: Unpack[AnalysisOptions],
) -> dict[str, object]:
    group_by = options.pop("group_by", None)
    field = options.pop("field", None)
    stats = options.pop("_stats", None)
    if group_by is not None or field is not None:
        return analyze_grouped(
            cache,
            catalog_store,
            cast(GroupedConfig, config),
            health_type,
            {**options, "group_by": group_by, "field": field, "_stats": stats},
        )
    return analyze_health(engine, catalog_store, config, health_type, **options)


def _validate_grouped_options(
    group_by: str | None,
    field: str | None,
    since: str | None,
    until: str | None,
    selectors: tuple[object, ...],
) -> None:
    if group_by not in ("day", "week", "month", "year") or not field or not since or not until:
        raise UsageError(
            "grouped analysis requires group_by (day, week, month, or year), field, since and until"
        )
    if any(selectors):
        raise UsageError("grouped analysis does not accept period, latest, all_history or compare")


# Grouped requests retain the same selectors as the ungrouped adapter.
def analyze_grouped(
    cache: HealthCache,
    catalog_store: Catalog,
    config: GroupedConfig,
    health_type: str,
    options: AnalysisOptions,
) -> dict[str, object]:
    period, latest = options["period"], options["latest"]
    since, until = options["since"], options["until"]
    all_history, compare = options["all_history"], options["compare"]
    group_by, field, _stats = options.get("group_by"), options.get("field"), options.get("_stats")
    _validate_grouped_options(group_by, field, since, until, (period, latest, all_history, compare))
    since = cast(str, since)
    until = cast(str, until)
    field = cast(str, field)
    group_by = cast(str, group_by)
    start = parse_instant_ms(since, timezone=config.timezone)
    end = parse_until_ms(until, timezone=config.timezone)
    if start > end:
        raise UsageError("since timestamp must not be after until timestamp")
    manifest = resolve_manifest(catalog_store.load(), health_type).manifest_id
    from .metric_forms import EXERCISE
    from .samsung_field_dictionary import (
        MYOTEST_OVERALL,
        myotest_field_path,
        myotest_value_fields,
    )

    definitions = myotest_value_fields() if manifest == EXERCISE else {}
    data_type = next(
        (
            key
            for key in definitions
            if field in (myotest_field_path(key), MYOTEST_OVERALL.replace("*", key))
        ),
        None,
    )
    if data_type is not None:
        from .myotest_analysis import analyze_myotest

        result = analyze_myotest(
            cache,
            field=field,
            data_type=data_type,
            unit=definitions[data_type].unit,
            since_ms=start,
            until_ms=end,
            group_by=group_by,
            timezone=config.timezone,
            workouts_only=field == MYOTEST_OVERALL.replace("*", data_type),
        )
        return {
            "manifest_id": manifest,
            "group_by": group_by,
            "timezone": str(config.timezone),
            "since": since,
            "until": until,
            **result,
        }
    return analyze_measurement_field(
        cache,
        config,
        _MeasurementSelection(manifest, field, start, end, group_by, since, until),
        _stats,
    )


@dataclass
class _MeasurementReader:
    records: Iterator[dict[str, object]]
    form: MetricForm
    scale: CategoryScale | ScoreCategoryScale | AgesScale | None
    scope: str
    include_numeric: bool
    missing_value: object
    timed: bool
    unreadable_records: int = 0
    read_ns: int = 0
    records_processed: int = 0

    def __iter__(self) -> Iterator[tuple[date | int, object]]:
        iterator = iter(self.records)
        while True:
            read_start = time.monotonic_ns() if self.timed else 0
            try:
                record = next(iterator)
            except StopIteration:
                if self.timed:
                    self.read_ns += time.monotonic_ns() - read_start
                break
            if self.timed:
                self.read_ns += time.monotonic_ns() - read_start
                self.records_processed += 1
            try:
                yield from observations(
                    record,
                    self.form,
                    self.scale,
                    scope=self.scope,
                    include_numeric=self.include_numeric,
                    missing_value=self.missing_value,
                )
            except UnreadableMeasurementPayloadError:
                self.unreadable_records += 1


def _validate_field_selection(
    cache: HealthCache,
    manifest: str,
    field: str,
    schemas: Registry,
    form_and_scale: tuple[MetricForm, CategoryScale | ScoreCategoryScale | AgesScale | None],
) -> None:
    form, scale = form_and_scale
    if form.shape != "scalar" or scale is not None:
        return
    policy = field_selection_policy(manifest, field, schemas)
    if policy == "invalid" or (
        policy == "observed" and field not in cache.numeric_fields(manifest, [field])
    ):
        raise UsageError("field selection is not approved for this manifest and field")


def _measurement_unit(manifest: str, field: str, schemas: Registry) -> str | None:
    declared = next(
        (
            item
            for item in schemas.get(manifest, {}).get("fields", [])
            if item.get("path") == field.split(".")
        ),
        None,
    )
    return metric_unit(manifest, field, declared)


@dataclass(frozen=True)
class _MeasurementSelection:
    manifest: str
    field: str
    start: int
    end: int
    group_by: str
    since: str
    until: str


def analyze_measurement_field(
    cache: HealthCache,
    config: GroupedConfig,
    selection: _MeasurementSelection,
    _stats: dict[str, int] | None,
) -> dict[str, object]:
    form = metric_form(selection.manifest, selection.field)
    if form is None:
        raise UsageError("unsupported measurement field")
    scale = CATEGORY_SCALES.get((selection.manifest, selection.field))
    scope = "records" if form.shape == "scalar" else "points"
    include_numeric = scale is None or isinstance(scale, (ScoreCategoryScale, AgesScale))

    schemas, _ = load_registry(config.cache_path)
    _validate_field_selection(cache, selection.manifest, selection.field, schemas, (form, scale))
    cache_start, cache_end = selection.start, selection.end
    if form.time_basis != "instant":
        cache_start, cache_end = utc_date_bounds(selection.start, selection.end, config.timezone)
    records = cache.iter_records(
        selection.manifest,
        since_ms=cache_start,
        until_ms=cache_end,
        scan_all=form.scan_all,
    )
    reader = _MeasurementReader(
        records,
        form,
        scale,
        scope,
        include_numeric,
        SCALAR_MISSING_VALUES.get((selection.manifest, selection.field)),
        _stats is not None,
    )

    scales: dict[str, Scale] | None = {scope: cast("Scale", scale)} if scale else None
    compute_start = time.monotonic_ns() if _stats is not None else 0
    try:
        buckets = grouped_analysis(
            reader,
            since_ms=selection.start,
            until_ms=selection.end,
            group_by=selection.group_by,
            timezone=config.timezone,
            category_scales=scales,
            include_numeric=include_numeric,
        )
    finally:
        if _stats is not None:
            elapsed = time.monotonic_ns() - compute_start
            _stats.update(
                read_ms=reader.read_ns // 1_000_000,
                compute_ms=max(0, elapsed - reader.read_ns) // 1_000_000,
                records_processed=reader.records_processed,
            )
    result: dict[str, object] = {
        "manifest_id": selection.manifest,
        "field": selection.field,
        "unit": _measurement_unit(selection.manifest, selection.field, schemas),
        "group_by": selection.group_by,
        "timezone": str(config.timezone),
        "since": selection.since,
        "until": selection.until,
        "buckets": buckets,
    }
    result["unit_status"] = metric_unit_status(
        selection.manifest, selection.field, cast(str | None, result["unit"])
    )
    if scale:
        result["category_scales"] = {scope: scale.describe()}
    if reader.unreadable_records:
        result["unreadable_records"] = reader.unreadable_records
    return result


# Both CLI and analysis use the same calendar and explicit-range comparison options.
def exercise_previous_bounds(
    bounds: tuple[int, int],
    *,
    period: str | None = None,
    today: date | None = None,
    timezone: ZoneInfo | None = None,
    bounded: bool = True,
) -> tuple[int, int]:
    since_ms, until_ms = bounds
    if period:
        return period_bounds(period, cast(date, today), offset=-1, tz=timezone)
    if not bounded:
        raise UsageError("exercise comparison requires a bounded interval")
    width = until_ms - since_ms + 1
    return since_ms - width, until_ms - width


def analyze_exercise(
    engine: HealthAnalysisEngine,
    since_ms: int,
    until_ms: int,
    selection: _BoundedSelection,
) -> dict[str, object]:
    previous = (
        exercise_previous_bounds(
            (since_ms, until_ms),
            period=None if selection.explicit_range else selection.period or "week",
            today=selection.today,
            timezone=selection.timezone,
            bounded=bool(selection.since and selection.until),
        )
        if selection.compare == "previous"
        else None
    )
    result = engine.exercise(since_ms, until_ms)
    if previous is not None:
        result["comparison"] = {"previous_period": engine.exercise(*previous)}
    return result


def _analysis_bounds(
    period: str | None,
    today: date,
    timezone: ZoneInfo,
    bounds: tuple[int | None, int | None],
    *,
    explicit_range: bool,
) -> tuple[int, int]:
    if explicit_range:
        since_ms, until_ms = bounds
        return since_ms if since_ms is not None else 0, until_ms if until_ms is not None else MAX_MS
    return period_bounds(period or "week", today, tz=timezone)


def _validate_analysis_options(
    period: str | None, compare: str | None, selectors: tuple[bool, bool, bool]
) -> None:
    if compare is not None and compare != "previous":
        raise UsageError(
            f"unsupported compare value: {compare!r}, only \x27previous\x27 is supported"
        )
    if period is not None and period not in ("day", "week", "month"):
        raise UsageError(f"unsupported period: {period!r}, must be one of: day, week, month")

    # Validate option exclusivity
    active_selectors = sum((bool(period), *selectors))
    if active_selectors > 1:
        raise UsageError(
            "options --latest, --period, --since/--until, and --all-history are mutually exclusive"
        )


def _parse_analysis_range(
    since: str | None, until: str | None, timezone: str
) -> tuple[int | None, int | None]:
    since_ms = parse_instant_ms(since, timezone=timezone) if since else None
    until_ms = parse_until_ms(until, timezone=timezone) if until else None
    if since_ms is not None and until_ms is not None and since_ms > until_ms:
        raise UsageError("since timestamp must not be after until timestamp")
    return since_ms, until_ms


@dataclass(frozen=True)
class _BoundedSelection:
    period: str | None
    today: date
    timezone: ZoneInfo
    since_ms: int | None
    until_ms: int | None
    explicit_range: bool
    compare: str | None
    since: str | None
    until: str | None


def _bounded_analysis(
    engine: HealthAnalysisEngine, norm_type: str, selection: _BoundedSelection, latest: bool
) -> dict[str, object]:
    if latest:
        kind = (
            "exercise" if norm_type in ("exercise", "com.samsung.health.exercise") else "activity"
        )
        raise UsageError(f"{kind} analysis does not support --latest")
    if norm_type in ("activity", "steps", "com.samsung.shealth.step_daily_trend"):
        bounds = _analysis_bounds(
            selection.period,
            selection.today,
            selection.timezone,
            (selection.since_ms, selection.until_ms),
            explicit_range=selection.explicit_range,
        )
        return engine.activity_interval(*bounds, compare_previous=(selection.compare == "previous"))
    sel_period = None if selection.explicit_range else selection.period or "week"
    start, end = _analysis_bounds(
        sel_period,
        selection.today,
        selection.timezone,
        (selection.since_ms, selection.until_ms),
        explicit_range=sel_period is None,
    )
    return analyze_exercise(engine, start, end, selection)


def _sleep_analysis(
    engine: HealthAnalysisEngine, selectors: tuple[object, ...]
) -> dict[str, object]:
    if any(selectors):
        raise UsageError("sleep analysis only supports --latest or default (no range selectors)")
    return engine.sleep_latest()


# The shared adapter receives the complete set of CLI and SDK selectors.
def analyze_health(
    engine: HealthAnalysisEngine,
    catalog_store: Catalog,
    config: AnalysisConfig,
    health_type: str,
    **options: Unpack[AnalysisOptions],
) -> dict[str, object]:
    period, latest = options["period"], options["latest"]
    since, until = options["since"], options["until"]
    all_history, compare = options["all_history"], options["compare"]
    today, specialized = options.get("today"), options.get("specialized", True)
    _validate_analysis_options(
        period, compare, (bool(latest), bool(since or until), bool(all_history))
    )
    norm_type = health_type.lower().replace("-", "_")
    if not specialized:
        norm_type = ""

    since_ms, until_ms = _parse_analysis_range(since, until, str(config.timezone))

    today = today or datetime.now(tz=config.timezone).date()
    explicit_range = bool(all_history or since or until)

    if norm_type in ("sleep", "com.samsung.health.sleep"):
        return _sleep_analysis(engine, (period, since, until, all_history, compare))

    if norm_type in (
        "activity",
        "steps",
        "com.samsung.shealth.step_daily_trend",
        "exercise",
        "com.samsung.health.exercise",
    ):
        return _bounded_analysis(
            engine,
            norm_type,
            _BoundedSelection(
                period,
                today,
                config.timezone,
                since_ms,
                until_ms,
                explicit_range,
                compare,
                since,
                until,
            ),
            latest,
        )
    # Generic manifest analysis
    resolved = resolve_manifest(catalog_store.load(), health_type)
    if compare:
        raise UsageError(f"compare is not supported for generic type '{health_type}'")
    if latest:
        return engine.generic_latest(resolved.manifest_id)
    bounds = _analysis_bounds(
        period,
        today,
        config.timezone,
        (since_ms, until_ms),
        explicit_range=explicit_range,
    )
    return engine.generic(resolved.manifest_id, *bounds)

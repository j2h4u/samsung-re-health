"""Request routing and cache-backed selection for health analysis."""

import time
from datetime import datetime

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
    ALERTED_HEART_RATE,
    UnreadableMeasurementPayload,
    metric_form,
)
from .samsung_field_dictionary import CATEGORY_SCALES, AgesScale, ScoreCategoryScale
from .semantics import SCALAR_MISSING_VALUES
from .universal import resolve_manifest


def daily_analysis(analytics, command, day):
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


def analyze_request(
    cache,
    engine,
    catalog_store,
    config,
    health_type,
    *,
    group_by=None,
    field=None,
    _stats=None,
    **options,
):
    if group_by is not None or field is not None:
        return analyze_grouped(
            cache,
            catalog_store,
            config,
            health_type,
            group_by=group_by,
            field=field,
            _stats=_stats,
            **options,
        )
    return analyze_health(engine, catalog_store, config, health_type, **options)


def analyze_grouped(
    cache,
    catalog_store,
    config,
    health_type,
    *,
    period,
    latest,
    since,
    until,
    all_history,
    compare,
    group_by,
    field,
    _stats,
):
    if group_by not in ("day", "week", "month", "year") or not field or not since or not until:
        raise UsageError(
            "grouped analysis requires group_by (day, week, month, or year), field, since and until"
        )
    if period or latest or all_history or compare:
        raise UsageError("grouped analysis does not accept period, latest, all_history or compare")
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
        cache, config, manifest, field, start, end, group_by, since, until, _stats
    )


def analyze_measurement_field(
    cache, config, manifest, field, start, end, group_by, since, until, _stats
):
    form = metric_form(manifest, field)
    if form is None:
        raise UsageError("unsupported measurement field")
    scale = CATEGORY_SCALES.get((manifest, field))
    scope = "records" if form.shape == "scalar" else "points"
    include_numeric = scale is None or isinstance(scale, (ScoreCategoryScale, AgesScale))
    missing_value = SCALAR_MISSING_VALUES.get((manifest, field))

    schemas, _ = load_registry(config.cache_path)
    if form.shape == "scalar" and scale is None:
        policy = field_selection_policy(manifest, field, schemas)
        if policy == "invalid" or (
            policy == "observed" and field not in cache.numeric_fields(manifest, [field])
        ):
            raise UsageError("field selection is not approved for this manifest and field")
    cache_start, cache_end = start, end
    if form.time_basis != "instant":
        cache_start, cache_end = utc_date_bounds(start, end, config.timezone)
    records = cache.iter_records(
        manifest,
        since_ms=cache_start,
        until_ms=cache_end,
        scan_all=manifest == ALERTED_HEART_RATE and form.shape != "scalar",
    )
    unreadable_records = 0
    read_ns = 0
    records_processed = 0

    def measurements():
        nonlocal unreadable_records, read_ns, records_processed
        iterator = iter(records)
        while True:
            read_start = time.monotonic_ns() if _stats is not None else 0
            try:
                record = next(iterator)
            except StopIteration:
                if _stats is not None:
                    read_ns += time.monotonic_ns() - read_start
                break
            if _stats is not None:
                read_ns += time.monotonic_ns() - read_start
                records_processed += 1
            try:
                yield from observations(record, form, scale, scope, include_numeric, missing_value)
            except UnreadableMeasurementPayload:
                unreadable_records += 1

    compute_start = time.monotonic_ns() if _stats is not None else 0
    try:
        buckets = grouped_analysis(
            measurements(),
            since_ms=start,
            until_ms=end,
            group_by=group_by,
            timezone=config.timezone,
            category_scales={scope: scale} if scale else None,
            include_numeric=include_numeric,
        )
    finally:
        if _stats is not None:
            elapsed = time.monotonic_ns() - compute_start
            _stats.update(
                read_ms=read_ns // 1_000_000,
                compute_ms=max(0, elapsed - read_ns) // 1_000_000,
                records_processed=records_processed,
            )
    result = {
        "manifest_id": manifest,
        "field": field,
        "unit": metric_unit(
            manifest,
            field,
            next(
                (
                    item
                    for item in schemas.get(manifest, {}).get("fields", [])
                    if item.get("path") == field.split(".")
                ),
                None,
            ),
        ),
        "group_by": group_by,
        "timezone": str(config.timezone),
        "since": since,
        "until": until,
        "buckets": buckets,
    }
    result["unit_status"] = metric_unit_status(manifest, field, result["unit"])
    if scale:
        result["category_scales"] = {scope: scale.describe()}
    if unreadable_records:
        result["unreadable_records"] = unreadable_records
    return result


def exercise_previous_bounds(
    since_ms, until_ms, *, period=None, today=None, timezone=None, bounded=True
):
    if period:
        return period_bounds(period, today, offset=-1, tz=timezone)
    if not bounded:
        raise UsageError("exercise comparison requires a bounded interval")
    width = until_ms - since_ms + 1
    return since_ms - width, until_ms - width


def analyze_exercise(
    engine, since_ms, until_ms, *, compare, period=None, today=None, timezone=None, bounded=True
):
    previous = (
        exercise_previous_bounds(
            since_ms, until_ms, period=period, today=today, timezone=timezone, bounded=bounded
        )
        if compare == "previous"
        else None
    )
    result = engine.exercise(since_ms, until_ms)
    if previous is not None:
        result["comparison"] = {"previous_period": engine.exercise(*previous)}
    return result


def analyze_health(
    engine,
    catalog_store,
    config,
    health_type,
    *,
    period,
    latest,
    since,
    until,
    all_history,
    compare,
    today=None,
    specialized=True,
):
    if compare is not None and compare != "previous":
        raise UsageError(
            f"unsupported compare value: {compare!r}, only \x27previous\x27 is supported"
        )
    if period is not None and period not in ("day", "week", "month"):
        raise UsageError(f"unsupported period: {period!r}, must be one of: day, week, month")

    # Validate option exclusivity
    active_selectors = sum((bool(latest), bool(period), bool(since or until), bool(all_history)))
    if active_selectors > 1:
        raise UsageError(
            "options --latest, --period, --since/--until, and --all-history are mutually exclusive"
        )

    norm_type = health_type.lower().replace("-", "_")

    tz_str = str(config.timezone)
    since_ms = parse_instant_ms(since, timezone=tz_str) if since else None
    until_ms = parse_until_ms(until, timezone=tz_str) if until else None

    if since_ms is not None and until_ms is not None and since_ms > until_ms:
        raise UsageError("since timestamp must not be after until timestamp")

    today = today or datetime.now(tz=config.timezone).date()

    if specialized and norm_type in ("sleep", "com.samsung.health.sleep"):
        if period or since or until or all_history or compare:
            raise UsageError(
                "sleep analysis only supports --latest or default (no range selectors)"
            )
        return engine.sleep_latest()

    if specialized and norm_type in ("activity", "steps", "com.samsung.shealth.step_daily_trend"):
        if latest:
            raise UsageError("activity analysis does not support --latest")
        if all_history:
            return engine.activity_interval(
                0,
                9_223_372_036_854_775_807,
                compare_previous=(compare == "previous"),
            )
        if since or until:
            return engine.activity_interval(
                since_ms if since_ms is not None else 0,
                until_ms if until_ms is not None else MAX_MS,
                compare_previous=(compare == "previous"),
            )
        sel_period = period or "week"
        s, u = period_bounds(sel_period, today, tz=config.timezone)
        return engine.activity_interval(s, u, compare_previous=(compare == "previous"))
    if specialized and norm_type in ("exercise", "com.samsung.health.exercise"):
        if latest:
            raise UsageError("exercise analysis does not support --latest")
        sel_period = None if all_history or since or until else period or "week"
        if sel_period:
            s, u = period_bounds(sel_period, today, tz=config.timezone)
        else:
            s = since_ms if since_ms is not None else 0
            u = until_ms if until_ms is not None else MAX_MS
        return analyze_exercise(
            engine,
            s,
            u,
            compare=compare,
            period=sel_period,
            today=today,
            timezone=config.timezone,
            bounded=bool(since and until),
        )
    # Generic manifest analysis
    resolved = resolve_manifest(catalog_store.load(), health_type)
    if compare:
        raise UsageError(f"compare is not supported for generic type '{health_type}'")
    if latest:
        return engine.generic_latest(resolved.manifest_id)
    if all_history:
        return engine.generic(resolved.manifest_id, 0, 9_223_372_036_854_775_807)
    if since or until:
        return engine.generic(
            resolved.manifest_id,
            since_ms if since_ms is not None else 0,
            until_ms if until_ms is not None else MAX_MS,
        )
    sel_period = period or "week"
    s, u = period_bounds(sel_period, today, tz=config.timezone)
    return engine.generic(resolved.manifest_id, s, u)

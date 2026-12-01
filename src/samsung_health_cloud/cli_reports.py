from __future__ import annotations

import argparse
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .analysis_engine import MAX_MS, HealthAnalysisEngine, period_bounds
from .analysis_request import analyze_exercise, exercise_previous_bounds
from .analytics import HealthAnalytics
from .cache import HealthCache
from .catalog import ManifestInfo
from .exceptions import UsageError
from .filters import parse_instant_ms, parse_until_ms
from .semantics import field_semantics
from .universal import resolve_manifest


def parse_day(value: str | None, timezone: str | ZoneInfo = "UTC") -> date:
    if value is None:
        tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
        return datetime.now(tz).date()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}, must be YYYY-MM-DD") from exc


def daily_report(
    command: str, cache: HealthCache, day_value: str | None, timezone: str | ZoneInfo = "UTC"
) -> dict:
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    analytics = HealthAnalytics(cache, timezone=tz)
    day = parse_day(day_value, timezone=tz)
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


def _validate_analysis_options(args: argparse.Namespace, query: str) -> None:
    if args.latest and (args.period or args.since or args.until or args.all_history):
        raise ValueError("--latest cannot be combined with an interval selector")
    if (args.since or args.until) and args.period:
        raise ValueError("--period cannot be combined with --since/--until")
    if args.all_history and (args.period or args.since or args.until):
        raise ValueError("--all-history cannot be combined with an interval selector")
    if query in {"sleep", "night", "sleep_analysis"}:
        if args.period or args.since or args.until or args.all_history or args.compare:
            raise ValueError("sleep analysis only supports --latest")
        return
    if query in {"activity", "distance", "steps", "step_daily_trend"} and args.latest:
        raise ValueError("--latest is not supported for activity")
    if query in {"exercise", "workout"} and args.latest:
        raise ValueError("--latest is not supported for exercise")
    if (
        query
        not in {
            "activity",
            "distance",
            "steps",
            "step_daily_trend",
            "exercise",
            "workout",
        }
        and args.compare
    ):
        raise ValueError("--compare is only supported for activity and exercise")


def validate_analysis_args(args: argparse.Namespace) -> None:
    query = getattr(args, "query", "").lower().replace("-", "_")
    _validate_analysis_options(args, query)
    since_ms, until_ms = _analysis_bounds(args)
    if query in {"exercise", "workout"} and args.compare == "previous":
        period = None if args.all_history or args.since or args.until else args.period or "week"
        tz = getattr(args, "timezone", None) or "UTC"
        tz = ZoneInfo(tz) if isinstance(tz, str) else tz
        try:
            exercise_previous_bounds(
                since_ms,
                until_ms,
                period=period,
                today=datetime.fromtimestamp(since_ms / 1000, tz).date() if period else None,
                timezone=tz,
                bounded=bool(args.since and args.until),
            )
        except UsageError as exc:
            raise ValueError(str(exc)) from exc


def _analysis_bounds(args: argparse.Namespace) -> tuple[int, int]:
    if args.all_history:
        return 0, MAX_MS
    tz = (
        ZoneInfo(args.timezone)
        if isinstance(getattr(args, "timezone", None), str)
        else ZoneInfo("UTC")
    )
    if args.since or args.until:
        since_ms = parse_instant_ms(args.since, timezone=tz) if args.since else 0
        until_ms = parse_until_ms(args.until, timezone=tz) if args.until else MAX_MS
        if since_ms > until_ms:
            raise ValueError("since must not be after until")
        return since_ms, until_ms
    now = datetime.now(tz)
    return period_bounds(args.period or "week", now.date(), tz=tz)


def analysis_report(
    args: argparse.Namespace, cache: HealthCache, manifests: list[ManifestInfo]
) -> dict:
    tz = (
        ZoneInfo(args.timezone)
        if isinstance(getattr(args, "timezone", None), str)
        else ZoneInfo("UTC")
    )
    engine = HealthAnalysisEngine(cache, timezone=tz)
    query = args.query.lower().replace("-", "_")
    _validate_analysis_options(args, query)
    if query in {"sleep", "night", "sleep_analysis"}:
        return engine.sleep_latest()
    if query in {"activity", "distance", "steps", "step_daily_trend"}:
        since_ms, until_ms = _analysis_bounds(args)
        result = engine.activity_interval(
            since_ms, until_ms, compare_previous=args.compare == "previous"
        )
        result["period"] = args.period or "week"
        return result
    since_ms, until_ms = _analysis_bounds(args)
    if query in {"exercise", "workout"}:
        period = None if args.all_history or args.since or args.until else args.period or "week"
        result = analyze_exercise(
            engine,
            since_ms,
            until_ms,
            compare=args.compare,
            period=period,
            today=datetime.fromtimestamp(since_ms / 1000, tz).date() if period else None,
            timezone=tz,
            bounded=bool(args.since and args.until),
        )
        if "comparison" in result:
            result["comparison_previous"] = result.pop("comparison")["previous_period"]
        return result
    return _generic_report(engine, args, manifests, since_ms, until_ms)


def _generic_report(
    engine: HealthAnalysisEngine,
    args: argparse.Namespace,
    manifests: list[ManifestInfo],
    since_ms: int,
    until_ms: int,
) -> dict:
    manifest = resolve_manifest(manifests, args.query)
    if args.latest:
        return engine.generic_latest(manifest.manifest_id)
    result = engine.generic(manifest.manifest_id, since_ms, until_ms)
    result.update({"since_ms": since_ms, "until_ms": until_ms})
    if args.compare == "previous" and since_ms > 0 and until_ms < MAX_MS:
        width = until_ms - since_ms + 1
        result["comparison_previous"] = engine.generic(
            manifest.manifest_id, since_ms - width, until_ms - width
        )
    return result


def schema_report(cache: HealthCache, manifests: list[ManifestInfo], query: str | None) -> dict:
    if query:
        manifest = resolve_manifest(manifests, query)
        result = HealthAnalysisEngine(cache).generic(manifest.manifest_id, 0, MAX_MS)
        result["schema_revision"] = manifest.schema_revision
        return result
    observed = official_count = convention_count = apk_count = open_source_count = (
        manifests_with_records
    ) = 0
    per_manifest = []
    for manifest in manifests:
        inventory = cache.manifest_inventory(manifest.manifest_id)
        fields = inventory["fields"]
        if not fields:
            continue
        manifests_with_records += 1
        coverage = _manifest_field_coverage(manifest.manifest_id, fields)
        observed += coverage["observed_fields"]
        official_count += coverage["officially_documented_fields"]
        convention_count += coverage["official_schema_convention_fields"]
        apk_count += coverage["apk_documented_fields"]
        open_source_count += coverage["open_source_documented_fields"]
        per_manifest.append(coverage)
    raw_count = observed - official_count - convention_count - apk_count - open_source_count
    return {
        "catalog_manifests": len(manifests),
        "manifests_with_records": manifests_with_records,
        "observed_manifest_fields": observed,
        "officially_documented_manifest_fields": official_count,
        "official_schema_convention_manifest_fields": convention_count,
        "apk_documented_manifest_fields": apk_count,
        "open_source_documented_manifest_fields": open_source_count,
        "raw_fallback_manifest_fields": raw_count,
        "ignored_fields": 0,
        "coverage_percent": 100.0,
        "fallback_guarantee": "Every undocumented field is retained under its raw name and receives type-aware neutral statistics.",
        "manifests": per_manifest,
    }


def _manifest_field_coverage(manifest_id: str, fields: list[str]) -> dict:
    statuses = [
        (field_semantics(manifest_id, field) or {"provenance": {"status": "raw_observed"}})[
            "provenance"
        ]["status"]
        for field in fields
    ]
    return {
        "manifest_id": manifest_id,
        "observed_fields": len(fields),
        "officially_documented_fields": statuses.count("official_documentation"),
        "official_schema_convention_fields": statuses.count("official_schema_convention"),
        "apk_documented_fields": statuses.count("apk_decompiled"),
        "open_source_documented_fields": statuses.count("open_source"),
        "raw_fallback_fields": statuses.count("raw_observed"),
        "ignored_fields": 0,
    }

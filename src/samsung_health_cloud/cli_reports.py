from __future__ import annotations

import argparse
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from .analysis_engine import MAX_MS, HealthAnalysisEngine, period_bounds
from .analysis_request import analyze_request, daily_analysis, exercise_previous_bounds
from .analytics import HealthAnalytics
from .cache import HealthCache
from .catalog import ManifestInfo
from .catalog_application import schema_report as schema_report
from .exceptions import UsageError
from .filters import parse_instant_ms, parse_until_ms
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
    return daily_analysis(analytics, command, day)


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
    aliases = {
        **dict.fromkeys(("sleep", "night", "sleep_analysis"), "sleep"),
        **dict.fromkeys(("activity", "distance", "steps", "step_daily_trend"), "activity"),
        **dict.fromkeys(("exercise", "workout"), "exercise"),
    }
    selected = aliases.get(query, args.query)
    since_ms, until_ms = _analysis_bounds(args) if selected != "sleep" else (0, 0)
    today = (
        datetime.fromtimestamp(since_ms / 1000, tz).date()
        if not (args.all_history or args.since or args.until) and selected != "sleep"
        else None
    )
    result = analyze_request(
        cache,
        engine,
        SimpleNamespace(load=lambda: manifests),
        SimpleNamespace(timezone=tz),
        selected,
        period=args.period,
        latest=args.latest,
        since=args.since,
        until=args.until,
        all_history=args.all_history,
        compare=args.compare,
        today=today,
        specialized=query in aliases,
    )
    if selected == "activity":
        result["period"] = args.period or "week"
    elif selected == "exercise" and "comparison" in result:
        result["comparison_previous"] = result.pop("comparison")["previous_period"]
    elif query not in aliases and not args.latest:
        result.update({"since_ms": since_ms, "until_ms": until_ms})
    return result

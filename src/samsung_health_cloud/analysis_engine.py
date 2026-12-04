"""Schema-adaptive and composite analytics over the private Samsung Health mirror."""

from __future__ import annotations

import contextlib
from collections import defaultdict
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import fmean, pstdev, stdev
from typing import NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from .cache import HealthCache
from .measurement_values import numeric_field_values
from .semantics import SCALAR_MISSING_VALUES, FieldSemantics, ValidRange, field_semantics

TZ = ZoneInfo("UTC")
MAX_MS = 9_223_372_036_854_775_807
MONTHS_PER_YEAR = 12
ALL_SOURCES = -2
AWAKE_STAGE = 40001
REM_STAGE = 40004


class FieldValidation(TypedDict):
    status: str
    checked_count: int
    unchecked_count: int
    violation_count: int
    rule: NotRequired[dict[str, object]]


class FieldSummary(TypedDict):
    observed_count: int
    missing_count: int
    null_count: int
    types: list[str]
    statistics: dict[str, object]
    provenance: Mapping[str, object]
    meaning: NotRequired[str]
    unit: NotRequired[str]
    enum: NotRequired[dict[int, str]]
    enum_exhaustive: NotRequired[bool]
    valid_range: NotRequired[ValidRange]
    max_length: NotRequired[int]
    validation: NotRequired[FieldValidation]


class GenericCoverage(TypedDict):
    observed_fields: int
    analyzed_fields: int
    ignored_fields: list[str]
    coverage_percent: float
    officially_documented_fields: int
    official_schema_convention_fields: int
    apk_documented_fields: int
    open_source_documented_fields: int
    raw_observed_fields: int
    validation: dict[str, object]


class GenericAnalysis(TypedDict):
    analysis: str
    manifest_id: str
    events: int
    fields: dict[str, FieldSummary]
    coverage: GenericCoverage


def _round(value: float) -> float:
    return round(float(value), 3)


def _is_sensitive_field(key: str) -> bool:
    low = key.lower()
    return (
        low.endswith("id")
        or "_id" in low
        or any(
            part in low
            for part in (
                "uuid",
                "comment",
                "pkg",
                "location",
                "latitude",
                "longitude",
                "address",
                "url",
                "uri",
                "file",
                "path",
                "device",
            )
        )
    )


def _range_validation(rule: ValidRange, values: list[object]) -> tuple[dict[str, object], int, int]:
    checked = [
        value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    violations = sum(
        (rule["minimum"] is not None and float(value) < rule["minimum"])
        or (rule["maximum"] is not None and float(value) > rule["maximum"])
        for value in checked
    )
    return dict(rule), len(checked), violations


def _enum_validation(
    enum: dict[int, str], values: list[object]
) -> tuple[dict[str, object], int, int]:
    checked = [value for value in values if isinstance(value, (str, int, float, bool))]
    return (
        {"allowed_values": sorted(enum)},
        len(checked),
        sum(value not in enum for value in checked),
    )


def _validate_field(documented: FieldSemantics, non_null: list[object]) -> FieldValidation:
    validation_rule: dict[str, object] | None = None
    violation_count = 0
    checked_count = 0
    if "valid_range" in documented:
        validation_rule, checked_count, violation_count = _range_validation(
            documented["valid_range"], non_null
        )
    elif "max_length" in documented:
        checked = [value for value in non_null if isinstance(value, str)]
        checked_count = len(checked)
        violation_count = sum(len(value) > documented["max_length"] for value in checked)
        validation_rule = {"maximum_length": documented["max_length"]}
    elif "enum" in documented and documented.get("enum_exhaustive", True):
        validation_rule, checked_count, violation_count = _enum_validation(
            documented["enum"], non_null
        )
    if validation_rule is not None:
        return {
            "status": "violations_found" if violation_count else "valid",
            "rule": validation_rule,
            "checked_count": checked_count,
            "unchecked_count": len(non_null) - checked_count,
            "violation_count": violation_count,
        }
    return {
        "status": "no_encoded_rule",
        "checked_count": 0,
        "unchecked_count": len(non_null),
        "violation_count": 0,
    }


def _numeric_statistics(numeric: list[float]) -> dict[str, object]:
    return {
        "count": len(numeric),
        "sum": _round(sum(numeric)),
        "mean": _round(fmean(numeric)),
        "population_standard_deviation": _round(pstdev(numeric)),
        "sample_standard_deviation": _round(stdev(numeric)) if len(numeric) > 1 else None,
        "minimum": _round(min(numeric)),
        "maximum": _round(max(numeric)),
        "latest": _round(numeric[-1]),
    }


def _collection_statistics(non_null: list[object]) -> dict[str, object]:
    if non_null and all(isinstance(value, dict) for value in non_null):
        objects = cast(list[dict[str, object]], non_null)
        return {
            "count": len(non_null),
            "object_keys": sorted({nested_key for value in objects for nested_key in value}),
        }
    if non_null and all(isinstance(value, list) for value in non_null):
        arrays = cast(list[list[object]], non_null)
        return {
            "count": len(non_null),
            "element_count": sum(len(value) for value in arrays),
        }
    return {"count": len(non_null)}


def _nonnumeric_statistics(non_null: list[object]) -> dict[str, object]:
    if non_null and all(isinstance(value, bool) for value in non_null):
        return {
            "count": len(non_null),
            "true": sum(value is True for value in non_null),
            "false": sum(value is False for value in non_null),
        }
    if non_null and all(isinstance(value, str) for value in non_null):
        return {
            "count": len(non_null),
            "unique_count": len(set(cast(list[str], non_null))),
            "values_redacted": True,
        }
    return _collection_statistics(non_null)


def _field_statistics(key: str, non_null: list[object], numeric: list[float]) -> dict[str, object]:
    if _is_sensitive_field(key):
        statistics: dict[str, object] = {"count": len(non_null), "values_redacted": True}
        with contextlib.suppress(TypeError):
            statistics["unique_count"] = len(set(cast(list[Hashable], non_null)))
        return statistics
    if numeric and len(numeric) == len(non_null):
        return _numeric_statistics(numeric)
    return _nonnumeric_statistics(non_null)


def _numeric_values(values: list[object]) -> list[float]:
    return [
        float(value)
        for value in values
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]


def _field_summary(
    manifest_id: str, key: str, observed: list[object], record_count: int
) -> FieldSummary:
    if (missing_value := SCALAR_MISSING_VALUES.get((manifest_id, key))) is not None:
        observed = [None if value == missing_value else value for value in observed]
    non_null = [value for value in observed if value is not None]
    type_names = sorted({type(value).__name__ for value in non_null})
    numeric = _numeric_values(non_null)
    statistics = _field_statistics(key, non_null, numeric)
    result: FieldSummary = {
        "observed_count": len(observed),
        "missing_count": record_count - len(observed),
        "null_count": sum(value is None for value in observed),
        "types": type_names or ["null"],
        "statistics": statistics,
        "provenance": {
            "status": "raw_observed",
            "source": "Samsung Health Cloud account data",
            "meaning": "Raw field name; no semantic meaning inferred.",
        },
    }
    documented = field_semantics(manifest_id, key)
    if documented is not None:
        cast(dict[str, object], result).update(documented)
        result["validation"] = _validate_field(documented, non_null)
    return result


def _has_numeric_interval(record: dict[str, object]) -> bool:
    start, end = record.get("start_time"), record.get("end_time")
    return (
        isinstance(start, (int, float))
        and not isinstance(start, bool)
        and isinstance(end, (int, float))
        and not isinstance(end, bool)
    )


def _session_relationship_validation(
    manifest_id: str, records: list[dict[str, object]], observed_keys: list[str]
) -> list[dict[str, object]]:
    relationship_validation: list[dict[str, object]] = []
    start_semantics = field_semantics(manifest_id, "start_time")
    end_semantics = field_semantics(manifest_id, "end_time")
    has_official_session_bounds = (
        start_semantics is not None
        and end_semantics is not None
        and start_semantics["provenance"]["status"] == "official_documentation"
        and end_semantics["provenance"]["status"] == "official_documentation"
    )
    if (
        has_official_session_bounds
        and "start_time" in observed_keys
        and "end_time" in observed_keys
    ):
        comparable = [record for record in records if _has_numeric_interval(record)]
        relationship_validation.append(
            {
                "rule": "end_time >= start_time",
                "checked_count": len(comparable),
                "unchecked_count": len(records) - len(comparable),
                "violation_count": sum(
                    cast(int | float, record["end_time"]) < cast(int | float, record["start_time"])
                    for record in comparable
                ),
            }
        )
    return relationship_validation


def _validation_coverage(
    fields: dict[str, FieldSummary], relationships: list[dict[str, object]]
) -> dict[str, object]:
    validations = [field["validation"] for field in fields.values() if "validation" in field]
    return {
        "fields_with_applicable_rule": sum(
            item["status"] != "no_encoded_rule" for item in validations
        ),
        "fields_without_encoded_rule": sum(
            item["status"] == "no_encoded_rule" for item in validations
        ),
        "checked_values": sum(item["checked_count"] for item in validations),
        "unchecked_values": sum(item["unchecked_count"] for item in validations),
        "violation_count": sum(item["violation_count"] for item in validations),
        "relationship_rules": relationships,
    }


def summarize_generic(manifest_id: str, records: list[dict[str, object]]) -> GenericAnalysis:
    """Provide useful numeric statistics without assuming a fixed Samsung schema."""
    observed_keys = sorted({key for record in records for key in record})
    fields = {
        key: _field_summary(
            manifest_id,
            key,
            [record[key] for record in records if key in record],
            len(records),
        )
        for key in observed_keys
    }
    status_counts: dict[str, int] = defaultdict(int)
    for field in fields.values():
        status_counts[cast(str, field["provenance"]["status"])] += 1
    relationship_validation = _session_relationship_validation(manifest_id, records, observed_keys)
    return {
        "analysis": "generic",
        "manifest_id": manifest_id,
        "events": len(records),
        "fields": fields,
        "coverage": {
            "observed_fields": len(observed_keys),
            "analyzed_fields": len(fields),
            "ignored_fields": [],
            "coverage_percent": 100.0,
            "officially_documented_fields": status_counts["official_documentation"],
            "official_schema_convention_fields": status_counts["official_schema_convention"],
            "apk_documented_fields": status_counts["apk_decompiled"],
            "open_source_documented_fields": status_counts["open_source"],
            "raw_observed_fields": status_counts["raw_observed"],
            "validation": _validation_coverage(fields, relationship_validation),
        },
    }


def _dt_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def period_bounds(
    period: str,
    anchor_date: date,
    tz: ZoneInfo | None = None,
    offset: int = 0,
) -> tuple[int, int]:
    target_tz = tz or TZ
    if period == "day":
        target_day = anchor_date + timedelta(days=offset)
        start = datetime.combine(target_day, time.min, target_tz)
        end = start + timedelta(days=1)
    elif period == "month":
        year = anchor_date.year
        month = anchor_date.month + offset
        while month < 1:
            month += 12
            year -= 1
        while month > MONTHS_PER_YEAR:
            month -= 12
            year += 1
        start = datetime(year, month, 1, tzinfo=target_tz)
        next_month = 1 if month == MONTHS_PER_YEAR else month + 1
        next_year = year + 1 if month == MONTHS_PER_YEAR else year
        end = datetime(next_year, next_month, 1, tzinfo=target_tz)
    else:
        start_day = anchor_date - timedelta(days=anchor_date.weekday()) + timedelta(weeks=offset)
        start = datetime.combine(start_day, time.min, target_tz)
        end = start + timedelta(days=7)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1


def _period_week(day: date, tz: ZoneInfo | None = None) -> tuple[int, int]:
    return period_bounds("week", day, tz=tz)


def summarize_activity(rows: list[dict[str, object]]) -> dict[str, object]:
    observed_days = {
        int(cast(int | float | str, row.get("day_time", row.get("start_time", 0)))) for row in rows
    }
    by_day: dict[int, dict[str, object]] = {}
    for row in rows:
        day = int(cast(int | float | str, row.get("day_time", row.get("start_time", 0))))
        if row.get("source_type") != ALL_SOURCES:
            continue
        current = by_day.get(day)
        if current is None or int(cast(int | float | str, row.get("update_time", 0))) >= int(
            cast(int | float | str, current.get("update_time", 0))
        ):
            by_day[day] = row
    return {
        "days_with_data": len(by_day),
        "days_without_authoritative_all_sources": len(observed_days - set(by_day)),
        "distance_km": round(
            sum(float(cast(int | float | str, row.get("distance", 0))) for row in by_day.values())
            / 1000,
            3,
        ),
        "steps": int(
            sum(float(cast(int | float | str, row.get("count", 0))) for row in by_day.values())
        ),
        "calories_kcal": round(
            sum(float(cast(int | float | str, row.get("calorie", 0))) for row in by_day.values()), 1
        ),
        "calculations": {
            "daily_selection": {
                "kind": "official_aggregation_selection",
                "rule": "source_type == -2 only",
                "meaning": "Samsung all-sources deduplicated daily record",
            },
            "period_totals": {
                "kind": "derived_basic",
                "formula": "sum selected daily all-sources records",
            },
        },
        "field_analysis": summarize_generic("com.samsung.shealth.step_daily_trend", rows),
    }


def compare_activity(current: dict[str, object], previous: dict[str, object]) -> dict[str, object]:
    diff = cast(float, current["distance_km"]) - cast(float, previous["distance_km"])
    return {
        "previous_distance_km": previous["distance_km"],
        "previous_days_with_data": previous["days_with_data"],
        "difference_km": round(diff, 3),
        "change_percent": round(100 * diff / cast(float, previous["distance_km"]), 1)
        if previous["distance_km"]
        else None,
        "more_than_previous": diff > 0,
    }


def _weighted_heart_rates(rows: list[dict[str, object]]) -> list[tuple[float, float]]:
    return [
        (
            float(cast(int | float, row["mean_heart_rate"])),
            float(
                cast(
                    int | float | str,
                    row.get(
                        "duration",
                        max(
                            1,
                            cast(int | float, row.get("end_time", 0))
                            - cast(int | float, row.get("start_time", 0)),
                        ),
                    ),
                )
            ),
        )
        for row in rows
        if isinstance(row.get("mean_heart_rate"), (int, float))
    ]


def _exercise_heart_rate(rows: list[dict[str, object]]) -> dict[str, object]:
    weighted = _weighted_heart_rates(rows)
    total_weight = sum(weight for _, weight in weighted)
    mins = numeric_field_values(rows, "min_heart_rate")
    maxs = numeric_field_values(rows, "max_heart_rate")
    if not weighted or not total_weight:
        return {"available": False}
    return {
        "events_with_heart_rate": len(weighted),
        "duration_weighted_mean_bpm": round(
            sum(value * weight for value, weight in weighted) / total_weight, 1
        ),
        "minimum_bpm": min(mins) if mins else None,
        "maximum_bpm": max(maxs) if maxs else None,
    }


def summarize_exercise(rows: list[dict[str, object]]) -> dict[str, object]:
    return {
        "analysis": "exercise",
        "events": len(rows),
        "duration_minutes": round(
            sum(float(cast(int | float | str, row.get("duration", 0))) for row in rows) / 60_000, 1
        ),
        "distance_km": round(
            sum(float(cast(int | float | str, row.get("distance", 0))) for row in rows) / 1000, 3
        ),
        "calories_kcal": round(
            sum(float(cast(int | float | str, row.get("calorie", 0))) for row in rows), 1
        ),
        "heart_rate": _exercise_heart_rate(rows),
        "calculations": {
            "events": {
                "kind": "derived_basic",
                "formula": "count exercise source records in interval",
            },
            "duration_minutes": {
                "kind": "derived_basic",
                "formula": "sum(duration) / 60000",
            },
            "distance_km": {
                "kind": "derived_basic",
                "formula": "sum(distance) / 1000",
            },
            "calories_kcal": {"kind": "derived_basic", "formula": "sum(calorie)"},
            "heart_rate.events_with_heart_rate": {
                "kind": "derived_basic",
                "formula": "count source records with numeric mean_heart_rate",
            },
            "heart_rate.duration_weighted_mean_bpm": {
                "kind": "derived_basic",
                "formula": "sum(mean_heart_rate * duration) / sum(duration)",
            },
            "heart_rate.minimum_bpm": {
                "kind": "derived_basic",
                "formula": "minimum of numeric min_heart_rate source fields",
            },
            "heart_rate.maximum_bpm": {
                "kind": "derived_basic",
                "formula": "maximum of numeric max_heart_rate source fields",
            },
        },
        "field_analysis": summarize_generic("com.samsung.health.exercise", rows),
    }


SleepStage = tuple[dict[str, object], int, float, float]


class Hypnogram(TypedDict):
    minutes: dict[str, float]
    asleep: float
    in_bed: float
    awake_periods: int
    rem_periods: int
    covered_stage_minutes: float
    invalid_stage_values: int
    invalid_stage_intervals: int
    stage_interval_overlap_count: int


def _valid_sleep_stages(
    start: int, end: int, stages: list[dict[str, object]], stage_names: dict[int, str]
) -> tuple[list[SleepStage], dict[str, float], int, int]:
    minutes = dict.fromkeys(stage_names.values(), 0.0)
    valid_stages: list[SleepStage] = []
    invalid_stage_values = invalid_stage_intervals = 0
    for row in stages:
        stage_code = row.get("stage")
        if (
            not isinstance(stage_code, int)
            or isinstance(stage_code, bool)
            or stage_code not in stage_names
        ):
            invalid_stage_values += 1
            continue
        row_start, row_end = row.get("start_time"), row.get("end_time")
        if (
            not isinstance(row_start, (int, float))
            or not isinstance(row_end, (int, float))
            or row_end < row_start
        ):
            invalid_stage_intervals += 1
            continue
        clipped_start, clipped_end = (
            max(float(start), float(row_start)),
            min(float(end), float(row_end)),
        )
        if clipped_end < clipped_start:
            invalid_stage_intervals += 1
            continue
        valid_stages.append((row, stage_code, clipped_start, clipped_end))
        minutes[stage_names[stage_code]] += (clipped_end - clipped_start) / 60_000
    return valid_stages, minutes, invalid_stage_values, invalid_stage_intervals


def _stage_periods(ordered: list[SleepStage], code: int) -> int:
    return sum(
        1
        for index, current in enumerate(ordered)
        if current[1] == code
        and (index == 0 or ordered[index - 1][1] != code or current[2] > ordered[index - 1][3])
    )


def reconcile_sleep_stages(start: int, end: int, stages: list[dict[str, object]]) -> Hypnogram:
    """Summarize valid stages clipped to the selected sleep session."""
    stage_names = {40001: "awake", 40002: "light", 40003: "deep", 40004: "rem"}
    valid_stages, minutes, invalid_stage_values, invalid_stage_intervals = _valid_sleep_stages(
        start, end, stages, stage_names
    )
    minutes = {key: round(value, 1) for key, value in minutes.items()}
    asleep = sum(minutes[key] for key in ("light", "deep", "rem"))
    in_bed = max(0, end - start) / 60_000
    ordered = sorted(valid_stages, key=lambda item: item[2])
    awake_periods = _stage_periods(ordered, AWAKE_STAGE)
    rem_periods = _stage_periods(ordered, REM_STAGE)
    merged_stage_intervals: list[list[float]] = []
    stage_interval_overlap_count = 0
    for _, _, interval_start, interval_end in ordered:
        if not merged_stage_intervals or interval_start >= merged_stage_intervals[-1][1]:
            merged_stage_intervals.append([interval_start, interval_end])
        else:
            stage_interval_overlap_count += 1
            merged_stage_intervals[-1][1] = max(merged_stage_intervals[-1][1], interval_end)
    covered_stage_minutes = (
        sum(
            interval_end - interval_start for interval_start, interval_end in merged_stage_intervals
        )
        / 60_000
    )
    return {
        "minutes": minutes,
        "asleep": asleep,
        "in_bed": in_bed,
        "awake_periods": awake_periods,
        "rem_periods": rem_periods,
        "covered_stage_minutes": covered_stage_minutes,
        "invalid_stage_values": invalid_stage_values,
        "invalid_stage_intervals": invalid_stage_intervals,
        "stage_interval_overlap_count": stage_interval_overlap_count,
    }


def _latest_sleep_episode(
    records: list[dict[str, object]],
) -> tuple[dict[str, object], int, int, object]:
    record = max(
        records, key=lambda row: cast(int | float, row.get("end_time", row.get("start_time", 0)))
    )
    start = int(cast(int | float | str, record.get("start_time", 0)))
    end = int(cast(int | float | str, record.get("end_time", start)))
    sleep_id = record.get("datauuid") or record.get("sleep_id")
    return record, start, end, sleep_id


def _matching_sleep_stages(
    stages: list[dict[str, object]], sleep_id: object
) -> list[dict[str, object]]:
    return [row for row in stages if not sleep_id or row.get("sleep_id") == sleep_id]


def _previous_sleep_episodes(
    records: list[dict[str, object]], start: int
) -> list[dict[str, object]]:
    return sorted(
        (row for row in records if cast(int | float, row.get("end_time", 0)) < start),
        key=lambda row: cast(int | float, row.get("end_time", 0)),
        reverse=True,
    )[:7]


def _sleep_episode_bounds(records: list[dict[str, object]]) -> tuple[int, int]:
    return (
        min(int(cast(int | float | str, row.get("start_time", 0))) for row in records),
        max(int(cast(int | float | str, row.get("end_time", 0))) for row in records),
    )


def _is_asleep_stage(row: dict[str, object]) -> bool:
    return isinstance(row.get("stage"), int) and row.get("stage") in {40002, 40003, 40004}


def _sleep_baseline(
    previous_source_records: list[dict[str, object]],
    prior_stages: list[dict[str, object]],
    asleep: float,
) -> dict[str, object]:
    asleep_by_id: dict[str, float] = defaultdict(float)
    for row in prior_stages:
        if _is_asleep_stage(row):
            asleep_by_id[str(row.get("sleep_id"))] += (
                max(
                    0,
                    cast(int | float, row.get("end_time", 0))
                    - cast(int | float, row.get("start_time", 0)),
                )
                / 60_000
            )
    prior_asleep: list[float] = []
    prior_efficiency: list[float] = []
    for row in previous_source_records:
        value = asleep_by_id.get(str(row.get("datauuid") or row.get("sleep_id")), 0)
        bed = (
            max(
                0,
                cast(int | float, row.get("end_time", 0))
                - cast(int | float, row.get("start_time", 0)),
            )
            / 60_000
        )
        if value:
            prior_asleep.append(value)
            if bed:
                prior_efficiency.append(100 * value / bed)
    return {
        "source_records": len(previous_source_records),
        "records_with_stages": len(prior_asleep),
        "arithmetic_mean_stage_asleep_minutes": round(fmean(prior_asleep), 1)
        if prior_asleep
        else None,
        "arithmetic_mean_derived_stage_efficiency_percent": round(fmean(prior_efficiency), 1)
        if prior_efficiency
        else None,
        "difference_from_record_mean_asleep_minutes": round(asleep - fmean(prior_asleep), 1)
        if prior_asleep
        else None,
    }


def _sleep_field_coverage(
    source_record: dict[str, object],
    stages: list[dict[str, object]],
    heart: list[dict[str, object]],
    oxygen_rows: list[dict[str, object]],
    snores: list[dict[str, object]],
) -> tuple[dict[str, GenericAnalysis], dict[str, object]]:
    sources = {
        "com.samsung.health.sleep": [source_record],
        "com.samsung.health.sleep_stage": stages,
        "com.samsung.health.heart_rate": heart,
        "com.samsung.health.oxygen_saturation": oxygen_rows,
        "com.samsung.shealth.sleep_snoring": snores,
    }
    field_analysis = {
        manifest: summarize_generic(manifest, rows) for manifest, rows in sources.items()
    }
    observed_field_count = sum(
        item["coverage"]["observed_fields"] for item in field_analysis.values()
    )
    official_field_count = sum(
        item["coverage"]["officially_documented_fields"] for item in field_analysis.values()
    )
    convention_field_count = sum(
        item["coverage"]["official_schema_convention_fields"] for item in field_analysis.values()
    )
    apk_field_count = sum(
        item["coverage"]["apk_documented_fields"] for item in field_analysis.values()
    )
    open_source_field_count = sum(
        item["coverage"]["open_source_documented_fields"] for item in field_analysis.values()
    )
    coverage: dict[str, object] = {
        "observed_fields": observed_field_count,
        "analyzed_fields": observed_field_count,
        "ignored_fields": [],
        "coverage_percent": 100.0,
        "officially_documented_fields": official_field_count,
        "official_schema_convention_fields": convention_field_count,
        "apk_documented_fields": apk_field_count,
        "open_source_documented_fields": open_source_field_count,
        "raw_observed_fields": observed_field_count
        - official_field_count
        - convention_field_count
        - apk_field_count
        - open_source_field_count,
    }
    return field_analysis, coverage


@dataclass
class SleepSources:
    source_record: dict[str, object]
    stages: list[dict[str, object]]
    heart: list[dict[str, object]]
    heart_values: list[float]
    oxygen_rows: list[dict[str, object]]
    oxygen_values: list[float]
    snores: list[dict[str, object]]


def _summarize_sleep(
    sources: SleepSources,
    hypnogram: Hypnogram,
    baseline: dict[str, object],
    bounds: tuple[int, int],
    tz: ZoneInfo,
) -> dict[str, object]:
    source_record, stages, heart, oxygen_rows, snores = (
        sources.source_record,
        sources.stages,
        sources.heart,
        sources.oxygen_rows,
        sources.snores,
    )
    start, end = bounds
    heart_values, oxygen_values = sources.heart_values, sources.oxygen_values
    asleep = hypnogram["asleep"]
    in_bed = hypnogram["in_bed"]
    field_analysis, coverage = _sleep_field_coverage(
        source_record, stages, heart, oxygen_rows, snores
    )
    return {
        "analysis": "sleep",
        "available": True,
        "start": datetime.fromtimestamp(start / 1000, TZ).isoformat(),
        "end": datetime.fromtimestamp(end / 1000, TZ).isoformat(),
        "time_in_bed_minutes": round(in_bed, 1),
        "asleep_minutes": round(asleep, 1),
        "reported_efficiency_percent": source_record.get("efficiency")
        if isinstance(source_record.get("efficiency"), (int, float))
        else None,
        "derived_stage_coverage_percent": round(
            100 * hypnogram["covered_stage_minutes"] / in_bed, 1
        )
        if in_bed
        else None,
        "stages_minutes": hypnogram["minutes"],
        "stage_interval_validation": {
            "invalid_stage_values": hypnogram["invalid_stage_values"],
            "invalid_intervals": hypnogram["invalid_stage_intervals"],
            "overlap_count": hypnogram["stage_interval_overlap_count"],
        },
        "stages_percent": {
            key: round(100 * value / asleep, 1) if asleep else 0
            for key, value in hypnogram["minutes"].items()
            if key != "awake"
        },
        "awake_periods_detected": hypnogram["awake_periods"],
        "rem_periods_detected": hypnogram["rem_periods"],
        "heart_rate": (
            {
                "samples": len(heart_values),
                "average_bpm": round(fmean(heart_values), 1),
                "minimum_bpm": min(heart_values),
                "maximum_bpm": max(heart_values),
            }
            if heart_values
            else {"available": False}
        ),
        "oxygen": (
            {
                "samples": len(oxygen_values),
                "average_percent": round(fmean(oxygen_values), 1),
            }
            if oxygen_values
            else {"available": False}
        ),
        "snoring": {"source_records": len(snores)},
        "baseline_previous_source_records": baseline,
        "joins": {
            "sleep_stages": {"join_kind": "sleep_id_when_available_plus_time_window"},
            "heart_rate": {
                "join_kind": "time_window_only",
                "meaning": "temporally concomitant measurements",
            },
            "oxygen_saturation": {
                "join_kind": "time_window_only",
                "meaning": "temporally concomitant measurements",
            },
            "snoring": {
                "join_kind": "time_window_only",
                "meaning": "temporally concomitant source records",
            },
        },
        "calculations": {
            "start": {
                "kind": "direct_account_field",
                "field": "com.samsung.health.sleep.start_time",
                "rendering": f"{getattr(tz, 'key', str(tz))} ISO-8601",
            },
            "end": {
                "kind": "direct_account_field",
                "field": "com.samsung.health.sleep.end_time",
                "rendering": f"{getattr(tz, 'key', str(tz))} ISO-8601",
            },
            "time_in_bed_minutes": {
                "kind": "derived_basic",
                "formula": "max(0, end_time - start_time) / 60000",
            },
            "stages_minutes": {
                "kind": "derived_basic",
                "formula": "sum valid clipped stage interval durations / 60000 grouped by official stage enum",
            },
            "asleep_minutes": {
                "kind": "derived_basic",
                "formula": "light_minutes + deep_minutes + rem_minutes",
            },
            "reported_efficiency_percent": {
                "kind": "direct_account_field",
                "field": "com.samsung.health.sleep.efficiency",
                "semantic_source": "apk_decompiled",
            },
            "derived_stage_coverage_percent": {
                "kind": "derived_basic",
                "formula": "100 * duration(union(clipped valid stage intervals)) / time_in_bed_minutes",
                "not_equivalent_to": "Samsung sleep efficiency",
            },
            "stages_percent": {
                "kind": "derived_basic",
                "formula": "100 * stage_minutes / (light_minutes + deep_minutes + rem_minutes); awake excluded",
            },
            "stage_interval_validation": {
                "kind": "derived_validation",
                "formula": "count unknown stage values, invalid intervals, and overlaps after clipping to source-record window",
            },
            "awake_periods_detected": {
                "kind": "derived_basic",
                "formula": "count starts of contiguous official AWAKE blocks, including the first interval",
                "not_equivalent_to": "number of conscious awakenings",
            },
            "rem_periods_detected": {
                "kind": "derived_basic",
                "formula": "count starts of contiguous official REM blocks, including the first interval",
            },
            "heart_rate.samples": {
                "kind": "derived_basic",
                "formula": "count numeric heart_rate values in time window",
            },
            "heart_rate.average_bpm": {
                "kind": "derived_basic",
                "formula": "arithmetic mean of numeric heart_rate values in time window",
            },
            "heart_rate.minimum_bpm": {
                "kind": "derived_basic",
                "formula": "minimum of numeric heart_rate values in time window",
            },
            "heart_rate.maximum_bpm": {
                "kind": "derived_basic",
                "formula": "maximum of numeric heart_rate values in time window",
            },
            "oxygen.samples": {
                "kind": "derived_basic",
                "formula": "count numeric spo2 values in time window",
            },
            "oxygen.average_percent": {
                "kind": "derived_basic",
                "formula": "arithmetic mean of numeric spo2 values in time window",
            },
            "snoring.source_records": {
                "kind": "derived_basic",
                "formula": "count snoring source records overlapping the time window",
            },
            "baseline_previous_source_records": {
                "kind": "derived_basic",
                "formula": "up to seven prior sleep source records ordered by end_time; nested means are arithmetic and differences subtract those means",
            },
        },
        "field_analysis": field_analysis,
        "coverage": coverage,
        "medical_notice": "Analyse descriptive, sans valeur diagnostique.",
    }


class HealthAnalysisEngine:
    def __init__(self, cache: HealthCache, *, timezone: str | ZoneInfo = "UTC"):
        self.cache = cache
        self.tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone

    def generic(self, manifest_id: str, since_ms: int, until_ms: int) -> dict[str, object]:
        return dict(
            summarize_generic(
                manifest_id,
                self.cache.records(manifest_id, since_ms=since_ms, until_ms=until_ms),
            )
        )

    def generic_latest(self, manifest_id: str) -> dict[str, object]:
        rows = self.cache.records(manifest_id, since_ms=0, until_ms=MAX_MS)
        if not rows:
            return dict(summarize_generic(manifest_id, []))
        latest = max(
            rows,
            key=lambda row: cast(
                int | float, row.get("end_time", row.get("start_time", row.get("update_time", 0)))
            ),
        )
        result: dict[str, object] = dict(summarize_generic(manifest_id, [latest]))
        result["event"] = "latest"
        return result

    def sleep_latest(self) -> dict[str, object]:
        source_records = self.cache.records("com.samsung.health.sleep", since_ms=0, until_ms=MAX_MS)
        if not source_records:
            return {
                "analysis": "sleep",
                "available": False,
                "reason": "no sleep source record",
            }
        source_record, start, end, sleep_id = _latest_sleep_episode(source_records)
        stages = _matching_sleep_stages(
            self.cache.records("com.samsung.health.sleep_stage", since_ms=start, until_ms=end),
            sleep_id,
        )
        hypnogram = reconcile_sleep_stages(start, end, stages)
        asleep = hypnogram["asleep"]

        heart = self.cache.records("com.samsung.health.heart_rate", since_ms=start, until_ms=end)
        heart_values = numeric_field_values(heart, "heart_rate")
        oxygen_rows = self.cache.records(
            "com.samsung.health.oxygen_saturation", since_ms=start, until_ms=end
        )
        oxygen_values = numeric_field_values(oxygen_rows, "spo2")
        snores = self.cache.records(
            "com.samsung.shealth.sleep_snoring", since_ms=start, until_ms=end
        )

        return _summarize_sleep(
            SleepSources(
                source_record, stages, heart, heart_values, oxygen_rows, oxygen_values, snores
            ),
            hypnogram,
            self._previous_sleep_baseline(source_records, start, asleep),
            (start, end),
            self.tz,
        )

    def _previous_sleep_baseline(
        self, source_records: list[dict[str, object]], start: int, asleep: float
    ) -> dict[str, object]:
        previous = _previous_sleep_episodes(source_records, start)
        if not previous:
            return {"source_records": 0}
        baseline_start, baseline_end = _sleep_episode_bounds(previous)
        prior_stages = self.cache.records(
            "com.samsung.health.sleep_stage", since_ms=baseline_start, until_ms=baseline_end
        )
        return _sleep_baseline(previous, prior_stages, asleep)

    def _activity_period(self, since_ms: int, until_ms: int) -> dict[str, object]:
        rows = self.cache.records(
            "com.samsung.shealth.step_daily_trend", since_ms=since_ms, until_ms=until_ms
        )
        return summarize_activity(rows)

    def activity_interval(
        self, since_ms: int, until_ms: int, *, compare_previous: bool = False
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "analysis": "activity",
            "since_ms": since_ms,
            "until_ms": until_ms,
            **self._activity_period(since_ms, until_ms),
        }
        if compare_previous:
            width = until_ms - since_ms + 1
            previous = self._activity_period(since_ms - width, until_ms - width)
            result["comparison"] = compare_activity(result, previous)
            cast(dict[str, object], result["calculations"])["comparison"] = {
                "kind": "derived_basic",
                "formula": "current period minus immediately preceding equal-width period; percent = 100 * difference / previous",
            }
        return result

    def activity_week(self, day: date, *, compare_previous: bool = False) -> dict[str, object]:
        since, until = _period_week(day, tz=self.tz)
        result = self.activity_interval(since, until, compare_previous=compare_previous)
        result["period"] = "week"
        return result

    def exercise(self, since_ms: int, until_ms: int) -> dict[str, object]:
        rows = self.cache.records(
            "com.samsung.health.exercise", since_ms=since_ms, until_ms=until_ms
        )
        return summarize_exercise(rows)

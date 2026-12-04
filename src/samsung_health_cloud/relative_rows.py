"""Pure projections of source-relative measurement series."""

import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import cast

from .measurement_values import is_measurement_number
from .metric_forms import (
    ACTIVITY_DAY,
    EXERCISE,
    UnreadableMeasurementPayloadError,
    measurement_list,
)
from .myotest import project_myotest_workout
from .stored_payloads import decode_payload


@dataclass(frozen=True)
class RelativeTable:
    source: str
    columns: tuple[tuple[str, str, str | None, str | None], ...]
    anchor_source: str = "start_time"
    anchor_label: str = "session_start_ms"


RELATIVE_TABLES = {
    (ACTIVITY_DAY, "activity_day_intervals"): RelativeTable(
        "extra_data",
        (
            ("point_index", "INTEGER", "extra_data.mActivityList[]", None),
            ("start_offset_ms", "INTEGER", "extra_data.mActivityList[].mStartTime", "ms"),
            ("end_offset_ms", "INTEGER", "extra_data.mActivityList[].mEndTime", "ms"),
            ("duration_ms", "INTEGER", "extra_data.mActivityList[].mDuration", "ms"),
        ),
        anchor_source="day_time",
    ),
    (ACTIVITY_DAY, "activity_day_units"): RelativeTable(
        "extra_data",
        (
            ("point_index", "INTEGER", "extra_data.mUnitDataList[]", None),
            ("start_offset_ms", "INTEGER", "extra_data.mUnitDataList[].mStartTime", "ms"),
            ("duration_ms", "INTEGER", "extra_data.mUnitDataList[].mTimeUnit", "ms"),
        ),
        anchor_source="day_time",
    ),
    (EXERCISE, "running_dynamics_points"): RelativeTable(
        "additional_internal",
        (
            ("service_index", "INTEGER", "additional_internal.data[]", None),
            ("series_index", "INTEGER", "additional_internal.data[].advanced_metrics[]", None),
            ("data_type", "TEXT", "additional_internal.data[].advanced_metrics[].data_type", None),
            (
                "point_index",
                "INTEGER",
                "additional_internal.data[].advanced_metrics[].chart_data[]",
                None,
            ),
            (
                "duration",
                "INTEGER",
                "additional_internal.data[].advanced_metrics[].chart_data[].duration",
                None,
            ),
            (
                "value",
                "REAL",
                "additional_internal.data[].advanced_metrics[].chart_data[].value",
                None,
            ),
            (
                "score",
                "REAL",
                "additional_internal.data[].advanced_metrics[].chart_data[].score",
                None,
            ),
            ("normalized_value", "REAL", None, None),
            ("value_unit", "TEXT", None, None),
            ("source_version", "INTEGER", "additional_internal.data[].version", None),
            ("score_category", "TEXT", None, None),
            ("score_status", "TEXT", None, None),
        ),
    ),
    (EXERCISE, "running_dynamics_ratings"): RelativeTable(
        "additional_internal",
        (
            ("service_index", "INTEGER", "additional_internal.data[]", None),
            ("series_index", "INTEGER", "additional_internal.data[].advanced_metrics[]", None),
            ("data_type", "TEXT", "additional_internal.data[].advanced_metrics[].data_type", None),
            ("source_version", "INTEGER", "additional_internal.data[].version", None),
            (
                "overall_score",
                "REAL",
                "additional_internal.data[].advanced_metrics[].overall_score",
                None,
            ),
            ("overall_category", "TEXT", None, None),
            ("overall_status", "TEXT", None, None),
        ),
    ),
    (EXERCISE, "exercise_laps"): RelativeTable(
        "additional_internal",
        (
            ("service_index", "INTEGER", "additional_internal.data[]", None),
            ("point_index", "INTEGER", "additional_internal.data[].intervals[]", None),
            ("interval", "INTEGER", "additional_internal.data[].intervals[].interval", None),
            (
                "interval_group",
                "INTEGER",
                "additional_internal.data[].intervals[].interval_group",
                None,
            ),
            (
                "interval_type",
                "INTEGER",
                "additional_internal.data[].intervals[].interval_type",
                None,
            ),
        ),
    ),
    ("com.samsung.health.ecg", "ecg_samples"): RelativeTable(
        "chart_data",
        (
            ("sample_index", "INTEGER", "chart_data.chart_values[]", None),
            ("value", "REAL", "chart_data.chart_values[]", None),
            ("sample_frequency", "REAL", "sample_frequency", "Hz"),
            ("offset_ms", "REAL", "chart_data.chart_values[]", "ms"),
        ),
    ),
    ("com.samsung.shealth.stress.histogram", "stress_calibration_bins"): RelativeTable(
        "histogram",
        (
            ("series", "TEXT", "histogram", None),
            ("bin_index", "INTEGER", "histogram", None),
            ("bin_value", "INTEGER", "histogram", None),
            ("histogram_version", "INTEGER", "histogram.version", None),
            ("base_hr", "INTEGER", "base_hr", None),
            ("decay_time_raw", "INTEGER", "decay_time", None),
        ),
        anchor_source="create_time",
        anchor_label="saved_at_ms",
    ),
}


def _exercise_laps(payload: Mapping[object, object]) -> Iterator[tuple[object, ...]]:
    for service_index, service in enumerate(measurement_list(payload.get("data"))):
        if not isinstance(service, dict):
            raise UnreadableMeasurementPayloadError
        service = cast(dict[object, object], service)
        if service.get("service_name") == "Laps":
            for index, point in enumerate(measurement_list(service.get("intervals"))):
                if not isinstance(point, dict):
                    raise UnreadableMeasurementPayloadError
                point = cast(dict[object, object], point)
                if any(
                    type(point.get(key)) is not int
                    for key in ("interval", "interval_group", "interval_type")
                ):
                    raise UnreadableMeasurementPayloadError
                yield (
                    service_index,
                    index,
                    point["interval"],
                    point["interval_group"],
                    point["interval_type"],
                )


def _decoded_payload(source: object) -> dict[object, object]:
    try:
        payload = decode_payload(source)
    except ValueError as exc:
        raise UnreadableMeasurementPayloadError from exc
    if not isinstance(payload, dict):
        raise UnreadableMeasurementPayloadError
    return cast(dict[object, object], payload)


def _relative_payload_rows(
    name: str, payload: Mapping[object, object], record: Mapping[str, object]
) -> Iterator[tuple[object, ...]]:
    if name in ("activity_day_intervals", "activity_day_units"):
        yield from _activity_rows(name, payload)
        return
    if name == "stress_calibration_bins":
        yield from _stress_rows(payload, record)
        return
    if name == "ecg_samples":
        yield from _ecg_rows(payload, record)
        return
    if name == "exercise_laps":
        yield from _exercise_laps(payload)
    else:
        for service in measurement_list(payload.get("data")):
            if not isinstance(service, dict):
                raise UnreadableMeasurementPayloadError


def relative_rows(name: str, record: Mapping[str, object]) -> Iterator[tuple[object, ...]]:
    """Yield ordered rows without inventing absolute point timestamps."""
    table = next(table for (_, table_name), table in RELATIVE_TABLES.items() if table_name == name)
    source = record.get(table.source)
    if name in ("running_dynamics_points", "running_dynamics_ratings"):
        points, ratings = project_myotest_workout(source)
        yield from points if name == "running_dynamics_points" else ratings
    elif source is not None:
        yield from _relative_payload_rows(name, _decoded_payload(source), record)


_DAY_MS = 86_400_000
_FLOAT_MAX_EXPONENT = 1023


def _valid_activity_values(values: tuple[object, ...], *, intervals: bool) -> bool:
    if any(type(value) is not int or value < 0 or value > _DAY_MS for value in values):
        return False
    values = cast(tuple[int, ...], values)
    if intervals:
        return values[1] > values[0] and values[2] == values[1] - values[0]
    return values[1] != 0 and values[0] + values[1] <= _DAY_MS


def _activity_rows(name: str, payload: Mapping[object, object]) -> Iterator[tuple[object, ...]]:
    intervals = name == "activity_day_intervals"
    collection = payload.get("mActivityList" if intervals else "mUnitDataList")
    if collection is None:
        return
    for index, item in enumerate(measurement_list(collection)):
        if not isinstance(item, dict):
            continue
        item = cast(dict[object, object], item)
        keys = ("mStartTime", "mEndTime", "mDuration") if intervals else ("mStartTime", "mTimeUnit")
        values = tuple(item.get(key) for key in keys)
        if not _valid_activity_values(values, intervals=intervals):
            continue
        yield index, *values
    return


def _stress_rows(
    payload: Mapping[object, object], record: Mapping[str, object]
) -> Iterator[tuple[object, ...]]:
    version = payload.get("version")
    base_hr, decay_time = record.get("base_hr"), record.get("decay_time")
    if type(version) is not int or any(
        value is not None and type(value) is not int for value in (base_hr, decay_time)
    ):
        raise UnreadableMeasurementPayloadError
    for series in ("values", "pwa"):
        if series == "pwa" and series not in payload:
            continue
        for index, value in enumerate(measurement_list(payload.get(series))):
            if type(value) is not int:
                raise UnreadableMeasurementPayloadError
            yield series, index, value, version, base_hr, decay_time


def _ecg_duration_matches(
    record: Mapping[str, object], values: list[object], frequency: int | float
) -> bool:
    start, end = record.get("start_time"), record.get("end_time")
    return (
        type(record.get("sample_count")) is int
        and record["sample_count"] == len(values)
        and type(start) is int
        and type(end) is int
        and abs((end - start) - len(values) * 1000 / frequency) <= 1000 / frequency
    )


def _ecg_timing(
    record: Mapping[str, object], values: list[object]
) -> tuple[int | float | None, float | None]:
    frequency = record.get("sample_frequency")
    step = None
    try:
        if (
            not is_measurement_number(frequency)
            or not math.isfinite(float(frequency))
            or frequency <= 0
        ):
            frequency = None
        elif math.isfinite(1000 / frequency) and _ecg_duration_matches(record, values, frequency):
            step = 1000 / frequency
    except OverflowError:
        if type(frequency) is int and frequency.bit_length() > _FLOAT_MAX_EXPONENT:
            frequency = None
    return cast(int | float | None, frequency), step


def _ecg_rows(
    payload: Mapping[object, object], record: Mapping[str, object]
) -> Iterator[tuple[object, ...]]:
    values = measurement_list(payload.get("chart_values"))
    frequency, step = _ecg_timing(record, values)
    for index, value in enumerate(values):
        if not is_measurement_number(value):
            raise UnreadableMeasurementPayloadError
        yield index, value, frequency, index * step if step is not None else None

"""Pure projections of source-relative measurement series."""

import math
from dataclasses import dataclass

from .measurement_values import is_measurement_number
from .metric_forms import ACTIVITY_DAY, EXERCISE, UnreadableMeasurementPayload
from .myotest import project_myotest_workout
from .stored_payloads import decode_payload


@dataclass(frozen=True)
class RelativeTable:
    source: str
    columns: tuple[tuple[str, str, str, str | None], ...]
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


def _list(value):
    if not isinstance(value, list):
        raise UnreadableMeasurementPayload
    return value


def relative_rows(name, record):
    """Yield ordered rows without inventing absolute point timestamps."""
    table = next(table for (_, table_name), table in RELATIVE_TABLES.items() if table_name == name)
    source = record.get(table.source)
    if name in ("running_dynamics_points", "running_dynamics_ratings"):
        points, ratings = project_myotest_workout(source)
        yield from points if name == "running_dynamics_points" else ratings
        return
    if source is None:
        return
    try:
        payload = decode_payload(source)
    except ValueError as exc:
        raise UnreadableMeasurementPayload from exc
    if not isinstance(payload, dict):
        raise UnreadableMeasurementPayload
    if name in ("activity_day_intervals", "activity_day_units"):
        intervals = name == "activity_day_intervals"
        collection = payload.get("mActivityList" if intervals else "mUnitDataList")
        if collection is None:
            return
        for index, item in enumerate(_list(collection)):
            if not isinstance(item, dict):
                continue
            keys = (
                ("mStartTime", "mEndTime", "mDuration")
                if intervals
                else ("mStartTime", "mTimeUnit")
            )
            values = tuple(item.get(key) for key in keys)
            if any(type(value) is not int or value < 0 or value > 86_400_000 for value in values):
                continue
            if intervals and (values[1] <= values[0] or values[2] != values[1] - values[0]):
                continue
            if not intervals and (values[1] == 0 or values[0] + values[1] > 86_400_000):
                continue
            yield index, *values
        return
    if name == "stress_calibration_bins":
        version = payload.get("version")
        base_hr, decay_time = record.get("base_hr"), record.get("decay_time")
        if type(version) is not int or any(
            value is not None and type(value) is not int for value in (base_hr, decay_time)
        ):
            raise UnreadableMeasurementPayload
        for series in ("values", "pwa"):
            if series == "pwa" and series not in payload:
                continue
            for index, value in enumerate(_list(payload.get(series))):
                if type(value) is not int:
                    raise UnreadableMeasurementPayload
                yield series, index, value, version, base_hr, decay_time
        return
    if name == "ecg_samples":
        frequency = record.get("sample_frequency")
        values = _list(payload.get("chart_values"))
        step = None
        try:
            if (
                not is_measurement_number(frequency)
                or not math.isfinite(float(frequency))
                or frequency <= 0
            ):
                frequency = None
            elif math.isfinite(1000 / frequency):
                start, end = record.get("start_time"), record.get("end_time")
                if (
                    type(record.get("sample_count")) is int
                    and record["sample_count"] == len(values)
                    and type(start) is int
                    and type(end) is int
                    and abs((end - start) - len(values) * 1000 / frequency) <= 1000 / frequency
                ):
                    step = 1000 / frequency
        except OverflowError:
            if type(frequency) is int and frequency.bit_length() > 1023:
                frequency = None
        for index, value in enumerate(values):
            if not is_measurement_number(value):
                raise UnreadableMeasurementPayload
            yield index, value, frequency, index * step if step is not None else None
        return
    for service_index, service in enumerate(_list(payload.get("data"))):
        if not isinstance(service, dict):
            raise UnreadableMeasurementPayload
        if name == "exercise_laps" and service.get("service_name") == "Laps":
            for index, point in enumerate(_list(service.get("intervals"))):
                if not isinstance(point, dict) or any(
                    type(point.get(key)) is not int
                    for key in ("interval", "interval_group", "interval_type")
                ):
                    raise UnreadableMeasurementPayload
                yield (
                    service_index,
                    index,
                    point["interval"],
                    point["interval_group"],
                    point["interval_type"],
                )

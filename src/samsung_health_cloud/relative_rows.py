"""Pure projections of source-relative measurement series."""

import math
from dataclasses import dataclass

from .metric_forms import EXERCISE, UnreadableMeasurementPayload, _number
from .stored_payloads import decode_payload


@dataclass(frozen=True)
class RelativeTable:
    source: str
    columns: tuple[tuple[str, str, str, str | None], ...]
    anchor_source: str = "start_time"
    anchor_label: str = "session_start_ms"


RELATIVE_TABLES = {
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

_DATA_TYPES = frozenset(
    (
        "asymmetry",
        "effective_contact_time",
        "effective_flight_time",
        "regularity",
        "undulation",
        "stiffness",
    )
)


def _list(value):
    if not isinstance(value, list):
        raise UnreadableMeasurementPayload
    return value


def relative_rows(name, record):
    """Yield ordered rows without inventing absolute point timestamps."""
    table = next(table for (_, table_name), table in RELATIVE_TABLES.items() if table_name == name)
    source = record.get(table.source)
    if source is None:
        return
    try:
        payload = decode_payload(source)
    except ValueError as exc:
        raise UnreadableMeasurementPayload from exc
    if not isinstance(payload, dict):
        raise UnreadableMeasurementPayload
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
            if not _number(frequency) or not math.isfinite(float(frequency)) or frequency <= 0:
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
            if not _number(value):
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
        elif name == "running_dynamics_points" and service.get("service_name") == "Myotest":
            for series_index, series in enumerate(_list(service.get("advanced_metrics"))):
                if not isinstance(series, dict):
                    raise UnreadableMeasurementPayload
                data_type = series.get("data_type")
                if not isinstance(data_type, str):
                    raise UnreadableMeasurementPayload
                if data_type not in _DATA_TYPES:
                    continue
                for index, point in enumerate(_list(series.get("chart_data"))):
                    if (
                        not isinstance(point, dict)
                        or type(point.get("duration")) is not int
                        or not _number(point.get("value"))
                        or (point.get("score") is not None and not _number(point["score"]))
                    ):
                        raise UnreadableMeasurementPayload
                    yield (
                        service_index,
                        series_index,
                        data_type,
                        index,
                        point["duration"],
                        point["value"],
                        point.get("score"),
                    )

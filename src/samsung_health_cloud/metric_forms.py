"""Measurement forms and pure projections from cached records."""

from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import cast

from .measurement_values import is_epoch_millis, is_measurement_number
from .stored_payloads import decode_payload


class UnreadableMeasurementPayloadError(ValueError):
    """A present measurement source could not be projected."""


UnreadableMeasurementPayload = UnreadableMeasurementPayloadError


def measurement_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise UnreadableMeasurementPayloadError
    return cast("list[object]", value)


@dataclass(frozen=True)
class MetricForm:
    field: str
    shape: str
    source: str
    value_key: str
    selector: str | None = None
    time_basis: str = "instant"
    collection_path: str | None = None
    time_field: str | None = None
    unit: str | None = None
    scan_all: bool = False


STRESS = "com.samsung.shealth.stress"
HRV = "com.samsung.health.hrv"
EXERCISE = "com.samsung.health.exercise"
CARDIO = "com.samsung.shealth.training_load"
CARDIO_DAILY = CARDIO + ".daily"
FITNESS_INDEX = "com.samsung.shealth.physical_fitness_score"
FITNESS_MISSION = FITNESS_INDEX + ".mission_workout"
SLEEP_COACHING_SESSION = "com.samsung.shealth.program.sleep_coaching.session"
SLEEP_COACHING_MISSION = "com.samsung.shealth.program.sleep_coaching.mission"
HEART_HEALTH_SCORE = "com.samsung.shealth.heart_health_score"
VITALS = "com.samsung.shealth.vitals.daily"
ALERTED_HEART_RATE = "com.samsung.shealth.alerted_heart_rate"
SCALAR_TIME_FIELDS = {
    "com.samsung.health.food_info": "create_time",
    CARDIO_DAILY: "time",
    FITNESS_INDEX: "create_time",
    FITNESS_MISSION: "day_time",
}
DAILY = {
    HEART_HEALTH_SCORE,
    VITALS,
    "com.samsung.shealth.activity.day_summary",
    "com.samsung.shealth.calories_burned",
    "com.samsung.shealth.step_daily_trend",
    "com.samsung.shealth.tracker.floors_day_summary",
    "com.samsung.shealth.tracker.pedometer_day_summary",
    "com.samsung.shealth.vitality_score",
}
AGES = "com.samsung.health.advanced_glycation_endproduct"
ACTIVITY_DAY = "com.samsung.shealth.activity.day_summary"
HOURLY_MOVEMENT = "extra_data.hourlyDataList.moveHourly"

# Paths are supported by observed payload shapes; units follow documented measurements.
_SERIES_UNITS = {
    STRESS: "score",
    HRV: "ms",
    "com.samsung.health.heart_rate": "bpm",
    "com.samsung.health.oxygen_saturation": "percent",
    "com.samsung.health.skin_temperature": "°C",
    "com.samsung.health.respiratory_rate": "breaths/min",
}
_EXERCISE_UNITS = {
    "heart_rate": "bpm",
    "speed": "m/s",
    "distance": "m",
    "cadence": "count/min",
    "calorie": "kcal",
    "percent_of_vo2max": "percent",
}
FORMS = {
    (manifest, f"{source}.{key}"): MetricForm(
        f"{source}.{key}",
        "points" if source == "live_data" else "intervals",
        source,
        key,
        unit=_EXERCISE_UNITS.get(key) if manifest == EXERCISE else _SERIES_UNITS.get(manifest),
    )
    for manifest, source, keys in (
        (STRESS, "binning_data", ("score", "score_min", "score_max")),
        (HRV, "binning_data", ("rmssd", "sdnn")),
        (
            "com.samsung.health.heart_rate",
            "binning_data",
            ("heart_rate", "heart_rate_min", "heart_rate_max"),
        ),
        ("com.samsung.health.oxygen_saturation", "binning", ("spo2", "spo2_min", "spo2_max")),
        ("com.samsung.health.skin_temperature", "binning_data", ("mean", "min", "max")),
        ("com.samsung.health.respiratory_rate", "binning_data", ("respiratory_rate",)),
        (
            EXERCISE,
            "live_data",
            ("percent_of_vo2max", "heart_rate", "speed", "distance", "cadence", "calorie"),
        ),
    )
    for key in keys
}
for _key in ("training_load", "recovery_time", "accumulated_training_load"):
    _field = f"binning_data.{_key}"
    FORMS[(CARDIO, _field)] = MetricForm(
        _field, "points", "binning_data", _key, time_field="time_in_millis", scan_all=True
    )
DESCRIBED_FORMS: dict[tuple[str, str], MetricForm] = {}
HEART_RATE_THRESHOLDS: dict[str, tuple[str | None, str]] = {
    "type": (None, "Original Samsung threshold mode; unknown integer codes are preserved"),
    "at": ("bpm", "Aerobic threshold"),
    "ant": ("bpm", "Anaerobic threshold"),
    "max_hr_custom": ("bpm", "Custom maximum heart rate"),
    "max_hr_auto": ("bpm", "Automatic maximum heart rate"),
    "rhr": ("bpm", "Resting heart rate"),
    "is_valid": (None, "Original Samsung validity flag: 0 false, 1 true"),
}
HEART_RATE_THRESHOLD_MODES = {
    0: "custom maximum heart rate",
    1: "automatic maximum heart rate",
    2: "AT/ANT",
    3: "heart rate reserve",
}
for _key, (_unit, _) in HEART_RATE_THRESHOLDS.items():
    _field = f"sensing_status.heart_rate.{_key}"
    DESCRIBED_FORMS[(EXERCISE, _field)] = MetricForm(
        _field, "object", "sensing_status", _key, unit=_unit
    )
FORMS[(ACTIVITY_DAY, HOURLY_MOVEMENT)] = MetricForm(
    HOURLY_MOVEMENT,
    "points",
    "extra_data",
    "moveHourly",
    collection_path="hourlyDataList",
    time_field="startTime",
    unit="boolean",
    scan_all=True,
)
RECOVERY_HEART_RATE = "com.samsung.shealth.exercise.recovery_heart_rate"
_field = "heart_rate.chart_data.heart_rate"
FORMS[(RECOVERY_HEART_RATE, _field)] = MetricForm(
    _field,
    "points",
    "heart_rate",
    "heart_rate",
    collection_path="chart_data",
    time_field="start_time",
    unit="bpm",
)
for _manifest, _source, _value, _time, _unit in (
    (EXERCISE, "location_data", "altitude", "start_time", None),
    (EXERCISE, "location_data", "accuracy", "start_time", None),
    (
        "com.samsung.health.advanced_glycation_endproduct.raw",
        "binning_data",
        "score",
        "timestamp",
        None,
    ),
    ("com.samsung.health.floors_climbed", "raw_data", "floor", "end_time", None),
):
    _field = f"{_source}.{_value}"
    FORMS[(_manifest, _field)] = MetricForm(
        _field, "points", _source, _value, time_field=_time, unit=_unit
    )
for _key in (
    "asymmetry",
    "effective_contact_time",
    "effective_flight_time",
    "regularity",
    "undulation",
    "stiffness",
):
    _field = f"additional_internal.Myotest.{_key}.overall_score"
    FORMS[(EXERCISE, _field)] = MetricForm(
        _field, "summary", "additional_internal", "overall_score", _key
    )
    _field = f"additional_internal.Myotest.{_key}.chart_data"
    DESCRIBED_FORMS[(EXERCISE, _field)] = MetricForm(
        _field,
        "points",
        "additional_internal",
        "",
        _key,
        time_basis="relative",
        time_field="duration",
    )
_field = "additional_internal.Laps.intervals"
DESCRIBED_FORMS[(EXERCISE, _field)] = MetricForm(
    _field, "intervals", "additional_internal", "", time_basis="unknown"
)
_field = "source_data"
DESCRIBED_FORMS[("com.samsung.shealth.exercise.route", _field)] = MetricForm(
    _field, "location_series", "source_data", "", time_basis="unknown"
)
for _manifest, _field, _shape, _source in (
    ("com.samsung.health.ecg", "chart_data.chart_values", "waveform", "chart_data"),
    ("com.samsung.health.ecg", "__data_blob", "binary", "__data_blob"),
    ("com.samsung.shealth.exercise.photo", "__image_blob", "binary", "__image_blob"),
    ("com.samsung.shealth.step_daily_trend", "binning_data", "series", "binning_data"),
    ("com.samsung.shealth.tracker.floors_day_summary", "binning_data", "series", "binning_data"),
    (
        "com.samsung.shealth.tracker.pedometer_day_summary",
        "binning_data",
        "series",
        "binning_data",
    ),
    ("com.samsung.shealth.activity.day_summary", "extra_data", "object", "extra_data"),
    ("com.samsung.shealth.calories_burned", "extra_data.activityList", "series", "extra_data"),
    ("com.samsung.shealth.stress", "histogram", "histogram", "histogram"),
):
    DESCRIBED_FORMS[(_manifest, _field)] = MetricForm(
        _field, _shape, _source, "", time_basis="unknown"
    )
_field = "binning_data.activity_level"
DESCRIBED_FORMS[("com.samsung.health.movement", _field)] = MetricForm(
    _field, "intervals", "binning_data", "activity_level", time_field="start_time"
)
for _value in ("heart_rate", "heart_rate_min", "heart_rate_max"):
    _field = f"binning_data.{_value}"
    FORMS[(ALERTED_HEART_RATE, _field)] = MetricForm(
        _field,
        "intervals",
        "binning_data",
        _value,
        time_field="start_time",
        unit="bpm",
        scan_all=True,
    )


def metric_form(manifest_id: str, field: str) -> MetricForm | None:
    """Return a confirmed nested form, or a scalar form for a top-level field."""
    if (manifest_id, field) in FORMS:
        return FORMS[(manifest_id, field)]
    if (manifest_id, field) in DESCRIBED_FORMS:
        return None
    if "." not in field:
        basis = (
            "utc_date"
            if manifest_id == AGES
            else "utc_midnight_date"
            if manifest_id in DAILY
            else "instant"
        )
        return MetricForm(
            field,
            "scalar",
            field,
            field,
            time_basis=basis,
            time_field=SCALAR_TIME_FIELDS.get(manifest_id),
        )
    return None


def measurement_payload(
    record: Mapping[str, object], form: MetricForm
) -> dict[object, object] | list[object] | None:
    """Decode and validate the common source shape for a confirmed nested form."""
    source = record.get(form.source)
    if source is None:
        return None
    try:
        payload = decode_payload(source, recursive=form.shape == "summary")
    except ValueError as exc:
        raise UnreadableMeasurementPayloadError from exc
    if form.shape == "summary":
        if not isinstance(payload, dict):
            raise UnreadableMeasurementPayloadError
        summary = cast("dict[object, object]", payload)
        if not isinstance(summary.get("data"), list):
            raise UnreadableMeasurementPayloadError
        return summary
    return _measurement_collection(payload, form)


def _measurement_collection(payload: object, form: MetricForm) -> list[object] | None:
    if form.collection_path is not None:
        if not isinstance(payload, dict):
            raise UnreadableMeasurementPayloadError
        payload = cast("dict[object, object]", payload)
        if (
            form == FORMS[(RECOVERY_HEART_RATE, "heart_rate.chart_data.heart_rate")]
            and "chart_data" not in payload
            and payload.get("is_valid") is False
        ):
            return []
        payload = payload.get(form.collection_path)
        if payload is None and form.field == HOURLY_MOVEMENT:
            return None
    if not isinstance(payload, list):
        raise UnreadableMeasurementPayloadError
    return cast("list[object]", payload)


def iter_measurements(
    record: Mapping[str, object], form: MetricForm, *, include_unrated: bool = False
) -> Iterator[tuple[date | int, object]]:
    """Yield measurement instants or UTC calendar dates and finite values."""
    if form.shape == "scalar":
        yield from _scalar_measurements(record, form, include_unrated=include_unrated)
        return
    payload = measurement_payload(record, form)
    if payload is None:
        return
    if form.shape == "summary":
        yield from _summary_measurements(record, form, cast("dict[object, object]", payload))
        return
    for item in cast("list[object]", payload):
        if isinstance(item, dict):
            item_data = cast("dict[object, object]", item)
            time, value = (
                item_data.get(form.time_field or "start_time"),
                item_data.get(form.value_key),
            )
            value = measurement_value(form, value)
            if is_epoch_millis(time) and (include_unrated or is_measurement_number(value)):
                yield time, value


def _scalar_measurements(
    record: Mapping[str, object], form: MetricForm, *, include_unrated: bool
) -> Iterator[tuple[date | int, object]]:
    value = record.get(form.value_key)
    if not include_unrated and not is_measurement_number(value):
        return
    if form.time_basis != "instant":
        day_time = record.get("day_time")
        if is_epoch_millis(day_time) and (
            form.time_basis == "utc_date" or day_time % 86_400_000 == 0
        ):
            with suppress(OverflowError, OSError, ValueError):
                yield datetime.fromtimestamp(day_time / 1000, UTC).date(), value
        return
    time = record.get(form.time_field or "start_time")
    if is_epoch_millis(time):
        yield time, value


def _summary_measurements(
    record: Mapping[str, object], form: MetricForm, payload: dict[object, object]
) -> Iterator[tuple[int, object]]:
    for service in cast("list[object]", payload["data"]):
        if not isinstance(service, dict):
            continue
        service_data = cast("dict[object, object]", service)
        if service_data.get("service_name") != "Myotest":
            continue
        metrics = service_data.get("advanced_metrics")
        if not isinstance(metrics, list):
            continue
        for metric in cast("list[object]", metrics):
            if (
                isinstance(metric, dict)
                and (metric_data := cast("dict[object, object]", metric)).get("data_type")
                == form.selector
            ):
                value = metric_data.get(form.value_key)
                time = record.get("start_time")
                if is_epoch_millis(time) and is_measurement_number(value):
                    yield time, value


def measurement_value(form: MetricForm, value: object) -> object:
    if form.field == HOURLY_MOVEMENT:
        return int(value) if type(value) is bool else None
    return value

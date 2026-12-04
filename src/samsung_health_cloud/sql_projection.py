"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import cast
from zoneinfo import ZoneInfo

from .measurement_values import is_epoch_millis, is_measurement_number
from .metric_forms import (
    AGES,
    ALERTED_HEART_RATE,
    EXERCISE,
    FITNESS_MISSION,
    HEART_HEALTH_SCORE,
    HOURLY_MOVEMENT,
    RECOVERY_HEART_RATE,
    SCALAR_TIME_FIELDS,
    SLEEP_COACHING_SESSION,
    STRESS,
    MetricForm,
    measurement_list,
    measurement_payload,
    measurement_value,
)
from .metric_scales import STRESS_VARIANT, Variant, resolve_ages
from .relative_rows import RELATIVE_TABLES, relative_rows
from .samsung_field_dictionary import CATEGORY_SCALES, AgesScale, CategoryScale, ScoreCategoryScale
from .semantics import (
    SCALAR_MISSING_VALUES,
    SEMANTICS,
)
from .sql_schema import (
    ALERTED_STRESS,
    CYCLE_DATES,
    CYCLE_LENGTHS,
    MOVEMENT,
    SLEEP,
    SLEEP_STAGE,
    SqlColumn,
    SqlDataset,
)
from .stored_payloads import decode_payload


@dataclass(frozen=True)
class ProjectionContext:
    since_ms: int
    until_ms: int
    start: int
    end: int
    timezone: ZoneInfo
    registered: Mapping[tuple[str, str], CategoryScale | ScoreCategoryScale | AgesScale]
    classify: Callable[..., tuple[str | None, str, str, str | None]]
    session_bounds: tuple[object, object] | None = None
    exercise_linked: bool = False
    device_models: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())


def opaque_id(mid: str, document_id: str) -> str:
    return hashlib.sha256((mid + "\0" + document_id).encode()).hexdigest()


def _plain_measurement(key: tuple[str, str | None], value: object) -> object:
    semantic = SEMANTICS.get((key[0], key[1])) if key[1] is not None else None
    if is_measurement_number(value) and (
        key in CATEGORY_SCALES or semantic is None or "enum" not in semantic or type(value) is int
    ):
        return value
    return None


def _plain_scalar(key: tuple[str, str | None], value: object) -> object:
    if key == ("com.samsung.health.food_info", "metric_serving_unit"):
        return value if value in ("g", "ml") else None
    if key == ("com.samsung.health.food_intake", "unit"):
        return value if isinstance(value, str) and re.fullmatch(r"-1|[0-9]{1,6}", value) else None
    if key == (FITNESS_MISSION, "week"):
        return (
            value if isinstance(value, str) and re.fullmatch(r"W[0-9]{2}-[0-9]{4}", value) else None
        )
    return _plain_measurement(key, value)


def _scalar_values(
    dataset: SqlDataset,
    record: dict[str, object],
    fields: tuple[SqlColumn, ...],
    ages_result: tuple[str | None, str | None, str, Variant | None] | None,
    classify: Callable[..., tuple[str | None, str, str, str | None]],
) -> list[object]:
    values: list[object] = []
    categories: dict[tuple[str, str | None], dict[str, object]] = {}
    for col in fields:
        value = record.get(col.source_path) if col.source_path is not None else None
        key = (dataset.manifest_id, col.source_path)
        missing = SCALAR_MISSING_VALUES.get((key[0], key[1])) if key[1] is not None else None
        if value == missing:
            value = None
        if col.category_part:
            if key == (AGES, "score"):
                label, code, status, variant = cast(
                    "tuple[str | None, str | None, str, Variant | None]", ages_result
                )
                age_categories: dict[str, object] = {
                    "label": label,
                    "status": status,
                    "code": code,
                    "scale_id": variant.scale_id if variant else None,
                }
                values.append(age_categories[col.category_part])
            else:
                if key not in categories:
                    categories[key] = dict(
                        zip(
                            ("label", "status", "scale_id", "code"),
                            classify(key, value),
                            strict=True,
                        )
                    )
                values.append(categories[key][col.category_part])
        else:
            values.append(_plain_scalar(key, value))
    return values


def _scalar_prefix(
    dataset: SqlDataset,
    record_id: str,
    axis: int | str,
    window: tuple[int, int],
    timezone: ZoneInfo,
) -> tuple[tuple[object, ...], tuple[SqlColumn, ...]] | None:
    if isinstance(axis, int):
        day = datetime.fromtimestamp(axis / 1000, timezone).date().isoformat()
        return (record_id, axis, day), dataset.payload_columns[3:]
    since_ms, until_ms = window
    first = datetime.fromtimestamp(since_ms / 1000, timezone).date().isoformat()
    last = datetime.fromtimestamp(until_ms / 1000, timezone).date().isoformat()
    if not first <= axis <= last:
        return None
    return (record_id, axis), dataset.payload_columns[2:]


def _scalar_axis(
    dataset: SqlDataset, record: dict[str, object], window: tuple[int, int]
) -> int | str | None:
    since_ms, until_ms = window
    basis = dataset.time_axis
    raw_time = record.get(
        SCALAR_TIME_FIELDS.get(dataset.manifest_id, "start_time")
        if basis == "instant"
        else "day_time"
    )
    if not is_epoch_millis(raw_time) or (basis == "utc_midnight_date" and raw_time % 86_400_000):
        return None
    if basis == "instant" and not since_ms <= raw_time <= until_ms:
        return None
    try:
        axis = (
            raw_time
            if basis == "instant"
            else datetime.fromtimestamp(raw_time / 1000, UTC).date().isoformat()
        )
    except (ValueError, OSError, OverflowError):
        return None
    return axis


def _scalar_row(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
    ages_result: tuple[str | None, str | None, str, Variant | None] | None,
) -> tuple[object, ...] | None:
    since_ms, until_ms, timezone = context.since_ms, context.until_ms, context.timezone
    axis = _scalar_axis(dataset, record, (since_ms, until_ms))
    if axis is None:
        return None
    projected = _scalar_prefix(dataset, record_id, axis, (since_ms, until_ms), timezone)
    if projected is None:
        return None
    prefix, fields = projected
    values = _scalar_values(dataset, record, fields, ages_result, context.classify)
    if dataset.manifest_id == HEART_HEALTH_SCORE or any(value is not None for value in values):
        return (*prefix, *values)
    return None


def _nested_bounds(
    dataset: SqlDataset, item: dict[object, object], form: MetricForm, window: tuple[int, int]
) -> tuple[int, int | None] | None:
    since_ms, until_ms = window
    axis = item.get(form.time_field or "start_time")
    end = item.get("end_time")
    if not is_epoch_millis(axis) or (
        (not is_epoch_millis(end) or end < axis or end < since_ms or axis > until_ms)
        if dataset.manifest_id == MOVEMENT
        else not since_ms <= axis <= until_ms
    ):
        return None
    return axis, end if is_epoch_millis(end) else None


def _nested_categories(
    dataset: SqlDataset,
    forms: tuple[MetricForm, ...],
    item: dict[object, object],
    category_fields: list[str],
    classify: Callable[..., tuple[str | None, str, str, str | None]],
) -> tuple[object, ...]:
    categories: tuple[object, ...] = ()
    for key in category_fields:
        value = item.get(key)
        if dataset.manifest_id == STRESS and key == "score":
            label, code, status = STRESS_VARIANT.classify(value)
            categories += (label, status, STRESS_VARIANT.scale_id, code)
        else:
            categories += classify(
                (dataset.manifest_id, next(form.field for form in forms if form.value_key == key)),
                value,
            )
    return categories


def _nested_prefix(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    position: tuple[int, int | None, int],
    timezone: ZoneInfo,
) -> tuple[object, ...]:
    axis, end, index = position
    prefix: tuple[object, ...] = (
        record_id,
        axis,
        datetime.fromtimestamp(axis / 1000, timezone).date().isoformat(),
        index,
    )
    if dataset.forms[0].shape == "intervals":
        prefix += (end,)
    if dataset.manifest_id == EXERCISE:
        prefix += (record_id,)
    elif dataset.manifest_id == RECOVERY_HEART_RATE:
        exercise_id = record.get("exercise_id")
        prefix += (
            opaque_id(EXERCISE, exercise_id)
            if isinstance(exercise_id, str) and exercise_id
            else None,
        )
    return prefix


def _nested_values(
    forms: tuple[MetricForm, ...], item: dict[object, object], has_categories: bool
) -> tuple[int | float | None, ...] | None:
    projected = tuple(
        value
        if is_measurement_number(value := measurement_value(form, item.get(form.value_key)))
        else None
        for form in forms
    )
    missing_hourly = forms[0].field == HOURLY_MOVEMENT and item.get(forms[0].value_key) is None
    return (
        projected
        if has_categories or missing_hourly or any(value is not None for value in projected)
        else None
    )


def _nested_rows(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
) -> Iterator[tuple[object, ...]]:
    since_ms, until_ms, timezone = context.since_ms, context.until_ms, context.timezone
    forms = dataset.forms
    payload = measurement_payload(record, forms[0])
    if payload is None:
        return
    if forms[0].shape == "summary":
        yield from _summary_rows(
            forms,
            cast("dict[object, object]", payload),
            record,
            record_id,
            context,
        )
        return
    category_fields = [
        form.value_key
        for form in forms
        if context.registered.get((dataset.manifest_id, form.field)) is not None
    ]
    for index, item in enumerate(measurement_list(payload)):
        if not isinstance(item, dict):
            continue
        item = cast("dict[object, object]", item)
        bounds = _nested_bounds(dataset, item, forms[0], (since_ms, until_ms))
        if bounds is None:
            continue
        axis, end = bounds
        projected = _nested_values(forms, item, bool(category_fields))
        if projected is not None:
            prefix = _nested_prefix(dataset, record, record_id, (axis, end, index), timezone)
            categories = _nested_categories(dataset, forms, item, category_fields, context.classify)
            yield (*prefix, *projected, *categories)


def _summary_values(forms: tuple[MetricForm, ...], metrics: list[object]) -> tuple[object, ...]:
    values = {
        cast("dict[object, object]", metric).get("data_type"): cast(
            "dict[object, object]", metric
        ).get("overall_score")
        for metric in metrics
        if isinstance(metric, dict)
    }
    return tuple(
        value if is_measurement_number(value := values.get(form.selector)) else None
        for form in forms
    )


def _summary_rows(
    forms: tuple[MetricForm, ...],
    payload: dict[object, object],
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
) -> Iterator[tuple[object, ...]]:
    since_ms, until_ms, timezone = context.since_ms, context.until_ms, context.timezone
    axis = record.get("start_time")
    if not is_epoch_millis(axis) or not since_ms <= axis <= until_ms:
        return
    for service in measurement_list(payload["data"]):
        if not isinstance(service, dict):
            continue
        service = cast("dict[object, object]", service)
        if service.get("service_name") != "Myotest":
            continue
        metrics = service.get("advanced_metrics")
        if not isinstance(metrics, list):
            continue
        projected = _summary_values(forms, cast("list[object]", metrics))
        if any(v is not None for v in projected):
            yield (
                record_id,
                axis,
                datetime.fromtimestamp(axis / 1000, timezone).date().isoformat(),
                record_id,
                *projected,
            )
    return


def _alert_heart_rate_values(
    record: dict[str, object], classify: Callable[..., tuple[str | None, str, str, str | None]]
) -> tuple[object, ...]:
    values = tuple(
        value if is_measurement_number(value := record.get(field)) else None
        for field in ("threshold", "heart_rate", "min", "max")
    )
    tag = record.get("tag_id")
    return (
        *values,
        tag if type(tag) is int else None,
        *classify((ALERTED_HEART_RATE, "tag_id"), tag),
    )


def _interval_bounds(
    record: dict[str, object], since_ms: int, until_ms: int
) -> tuple[int, int] | None:
    start, end = record.get("start_time"), record.get("end_time")
    if (
        not is_epoch_millis(start)
        or not is_epoch_millis(end)
        or end < start
        or end < since_ms
        or start > until_ms
    ):
        return None
    return start, end


def _interval_row(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
) -> tuple[object, ...] | None:
    since_ms, until_ms, timezone = context.since_ms, context.until_ms, context.timezone
    bounds = _interval_bounds(record, since_ms, until_ms)
    if bounds is None:
        return None
    start, end = bounds
    if dataset.manifest_id in (ALERTED_STRESS, ALERTED_HEART_RATE):
        row = (
            record_id,
            start,
            end,
            end - start,
            datetime.fromtimestamp(start / 1000, timezone).date().isoformat(),
        )
        if dataset.manifest_id == ALERTED_HEART_RATE:
            row += _alert_heart_rate_values(record, context.classify)
        return row
    sleep_id = record_id
    if dataset.manifest_id == SLEEP_STAGE:
        parent = record.get("sleep_id")
        sleep_id = opaque_id(SLEEP, parent) if isinstance(parent, str) and parent else None
    row = (
        record_id,
        start,
        end,
        end - start,
        datetime.fromtimestamp(start / 1000, timezone).date().isoformat(),
        sleep_id,
    )
    if dataset.manifest_id == SLEEP_STAGE:
        stage = record.get("stage")
        row += (
            stage if type(stage) is int else None,
            *context.classify((dataset.manifest_id, "stage"), stage),
        )
    return row


def _utc_day(value: object) -> str | None:
    if not is_epoch_millis(value) or value % 86_400_000:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


_MAX_COACHING_ANSWER_LENGTH = 1024
_MAX_COACHING_ANSWERS = 5


def _coaching_answer_codes(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_COACHING_ANSWER_LENGTH:
        return None
    try:
        codes = cast("object", json.loads(value))
    except ValueError:
        return None
    if isinstance(codes, list):
        values = cast("list[object]", codes)
        if len(values) <= _MAX_COACHING_ANSWERS and all(
            isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code) for code in values
        ):
            return json.dumps(values)
    return None


def _document_row(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
) -> tuple[object, ...] | None:
    start, end, timezone = context.start, context.end, context.timezone

    def integer(key: str) -> int | None:
        value = record.get(key)
        return value if type(value) is int else None

    if dataset.name in ("sleep_coaching_sessions", "sleep_coaching_missions", "cycle_predictions"):
        return _dated_document_row(dataset, record, record_id, context, integer)
    axis_field = (
        "date"
        if dataset.name == "best_records"
        else "create_time"
        if dataset.name == "com_samsung_shealth_exercise_route_scalars"
        else "start_time"
    )
    axis = record.get(axis_field)
    if not is_epoch_millis(axis) or not start <= axis <= end:
        return None
    day = datetime.fromtimestamp(axis / 1000, timezone).date().isoformat()
    return _timestamped_document_row(
        dataset, record, (record_id, axis, day), integer, context.exercise_linked
    )


def _hr_zone_row(
    record: dict[str, object], prefix: tuple[str, int, str], integer: Callable[[str], int | None]
) -> tuple[object, ...]:
    activity_type = record.get("exercise_id")
    return (
        *prefix,
        activity_type
        if isinstance(activity_type, str) and activity_type.isascii() and activity_type.isdecimal()
        else None,
        integer("version"),
        integer("zone_type"),
    )


def _photo_row(record: dict[str, object], prefix: tuple[str, int, str]) -> tuple[object, ...]:
    record_id, axis, day = prefix
    parent, image = record.get("exercise_id"), record.get("__image_blob")
    return (
        record_id,
        opaque_id(EXERCISE, parent) if isinstance(parent, str) and parent else None,
        axis,
        day,
        int(isinstance(image, str) and bool(image)),
    )


def _timestamped_document_row(
    dataset: SqlDataset,
    record: dict[str, object],
    prefix: tuple[str, int, str],
    integer: Callable[[str], int | None],
    exercise_linked: bool,
) -> tuple[object, ...] | None:
    record_id, axis, day = prefix
    if dataset.name == "exercise_heart_rate_thresholds":
        return _heart_rate_threshold_row(record, record_id, axis, day)
    if dataset.name == "exercise_hr_zone_settings":
        return _hr_zone_row(record, prefix, integer)
    if dataset.name == "com_samsung_shealth_exercise_route_scalars":
        return (
            record_id,
            axis,
            day,
            *(
                value if is_measurement_number(value := record.get(field)) else None
                for field in (
                    "distance",
                    "duration",
                    "altitude_gain",
                    "altitude_loss",
                    "mean_grade",
                )
            ),
        )
    if dataset.name == "exercise_photos":
        return _photo_row(record, prefix)
    if dataset.name == "mood_entries":
        return (record_id, axis, day, integer("mood_type"), integer("is_ai_generated"))
    parent = record.get("source_id")
    value = record.get("value")
    return (
        record_id,
        axis,
        day,
        integer("type"),
        integer("extra_type"),
        value if is_measurement_number(value) else None,
        opaque_id(EXERCISE, cast("str", parent)) if exercise_linked else None,
    )


def _heart_rate_threshold_row(
    record: dict[str, object], record_id: str, axis: int, day: str
) -> tuple[object, ...] | None:
    source = record.get("sensing_status")
    if source is None:
        return None
    payload = decode_payload(source)
    if not isinstance(payload, dict):
        raise ValueError("Invalid sensing status")
    heart_rate = cast("dict[object, object]", payload).get("heart_rate")
    if heart_rate is None:
        return None
    if not isinstance(heart_rate, dict):
        raise ValueError("Invalid heart rate thresholds")
    heart_rate = cast("dict[object, object]", heart_rate)
    values = tuple(
        value if type(value := heart_rate.get(key)) is int and -(2**63) <= value < 2**63 else None
        for key in ("type", "at", "ant", "max_hr_custom", "max_hr_auto", "rhr")
    )
    valid = heart_rate.get("is_valid")
    return (
        record_id,
        axis,
        day,
        record_id,
        *values,
        int(valid) if type(valid) is bool else None,
    )


def _sleep_mission_row(
    record: dict[str, object],
    record_id: str,
    window: tuple[int, int],
    session_bounds: tuple[object, object] | None,
    integer: Callable[[str], int | None],
) -> tuple[object, ...] | None:
    start, end = window
    parent, day_index = _mission_reference(record), integer("day_index")
    if parent is None or day_index is None:
        return None
    bounds = session_bounds
    if not bounds or not is_epoch_millis(bounds[0]) or not is_epoch_millis(bounds[1]):
        return None
    first, last = cast("int", bounds[0]), cast("int", bounds[1])
    day_ms = first + day_index * 86_400_000
    day = _utc_day(day_ms)
    if day is None or not start <= day_ms <= min(end, last):
        return None
    code = record.get("mission_id")
    return (
        record_id,
        opaque_id(SLEEP_COACHING_SESSION, parent),
        day,
        day_index,
        code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code) else None,
        integer("is_done"),
        integer("priority"),
        integer("is_key_habit"),
        integer("selected_option"),
        integer("time_tag"),
        _coaching_answer_codes(record.get("answer")),
    )


def _coaching_session_row(
    record: dict[str, object], record_id: str, integer: Callable[[str], int | None]
) -> tuple[object, ...] | None:
    first, last = record.get("start_date"), record.get("end_date")
    first_day, last_day = _utc_day(first), _utc_day(last)
    if first_day is None or last_day is None or cast("int", last) < cast("int", first):
        return None
    return (
        record_id,
        first_day,
        last_day,
        integer("type"),
        integer("mission_count"),
        integer("goal"),
        integer("motivation"),
        integer("latest_level"),
        integer("is_report_read"),
    )


def _dated_document_row(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
    integer: Callable[[str], int | None],
) -> tuple[object, ...] | None:
    start, end = context.start, context.end
    if dataset.name == "sleep_coaching_sessions":
        return _coaching_session_row(record, record_id, integer)
    if dataset.name == "sleep_coaching_missions":
        return _sleep_mission_row(record, record_id, (start, end), context.session_bounds, integer)
    if dataset.name == "cycle_predictions":
        first = record.get("menstruation_start_date")
        dates = tuple(_utc_day(record.get(field)) for field in CYCLE_DATES)
        if dates[0] is None or not start <= cast("int", first) <= end:
            return None
        return (
            record_id,
            *dates,
            *(integer(field) for field in CYCLE_LENGTHS),
            integer("ovulation_status"),
            integer("is_menstrual_cycle_completed"),
        )
    return None


def _mission_reference(record: dict[str, object]) -> str | None:
    parent, day_index = record.get("session_id"), record.get("day_index")
    if isinstance(parent, str) and parent and type(day_index) is int and day_index >= 0:
        return parent
    return None


def document_references(
    dataset: SqlDataset, record: dict[str, object], start: int, end: int, timezone: ZoneInfo
) -> tuple[str | None, str | None]:
    """Find related documents needed to project a record, after validating its anchor."""
    if dataset.name == "sleep_coaching_missions":
        return _mission_reference(record), None
    if dataset.name == "best_records":
        parent, axis = record.get("source_id"), record.get("date")
        if is_epoch_millis(axis) and start <= axis <= end:
            datetime.fromtimestamp(axis / 1000, timezone)
            if isinstance(parent, str) and parent:
                return None, parent
    return None, None


def _relative_record_rows(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    window: tuple[int, int, int, int],
    timezone: ZoneInfo,
) -> Iterator[tuple[tuple[object, ...], Variant | None]]:
    since_ms, until_ms, start, end = window
    start_time = record.get(RELATIVE_TABLES[(dataset.manifest_id, dataset.name)].anchor_source)
    if dataset.time_axis == "utc_midnight_date":
        day = _utc_day(start_time)
        if day is None or not start <= cast("int", start_time) <= end:
            return
        prefix = (record_id, day)
    else:
        if not is_epoch_millis(start_time) or not since_ms <= start_time <= until_ms:
            return
        prefix = (
            record_id,
            start_time,
            datetime.fromtimestamp(start_time / 1000, timezone).date().isoformat(),
        )
    if dataset.manifest_id == EXERCISE:
        prefix += (record_id,)
    for row in relative_rows(dataset.name, record):
        yield (*prefix, *row), None


def _present_row(
    row: tuple[object, ...] | None, variant: Variant | None = None
) -> Iterator[tuple[tuple[object, ...], Variant | None]]:
    if row is not None:
        yield row, variant


def project_record(
    dataset: SqlDataset,
    record: dict[str, object],
    record_id: str,
    context: ProjectionContext,
) -> Iterator[tuple[tuple[object, ...], Variant | None]]:
    """Project one decoded record and report any observed AGEs scale variant."""
    since_ms, until_ms = context.since_ms, context.until_ms
    start, end, timezone = context.start, context.end, context.timezone
    if dataset.source == "document":
        row = _document_row(dataset, record, record_id, context)
        yield from _present_row(row)
    elif dataset.source == "relative":
        yield from _relative_record_rows(
            dataset, record, record_id, (since_ms, until_ms, start, end), timezone
        )
    elif dataset.source == "interval":
        row = _interval_row(dataset, record, record_id, context)
        yield from _present_row(row)
    elif dataset.source is None:
        ages_result = resolve_ages(record) if dataset.manifest_id == AGES else None
        row = _scalar_row(dataset, record, record_id, context, ages_result)
        yield from _present_row(row, ages_result[3] if ages_result is not None else None)
    else:
        for row in _nested_rows(dataset, record, record_id, context):
            yield row, None

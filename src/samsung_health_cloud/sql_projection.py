"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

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
    measurement_payload,
    measurement_value,
)
from .metric_scales import STRESS_VARIANT, resolve_ages
from .relative_rows import RELATIVE_TABLES, relative_rows
from .samsung_field_dictionary import CATEGORY_SCALES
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
)
from .stored_payloads import decode_payload


def opaque_id(mid: str, document_id: str) -> str:
    return hashlib.sha256((mid + "\0" + document_id).encode()).hexdigest()


def _scalar_row(dataset, record, record_id, since_ms, until_ms, timezone, ages_result, classify):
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
    if basis == "instant":
        day = datetime.fromtimestamp(raw_time / 1000, timezone).date().isoformat()
        prefix, fields = (record_id, axis, day), dataset.columns[3:]
    else:
        first = datetime.fromtimestamp(since_ms / 1000, timezone).date().isoformat()
        last = datetime.fromtimestamp(until_ms / 1000, timezone).date().isoformat()
        if not first <= axis <= last:
            return None
        prefix, fields = (record_id, axis), dataset.columns[2:]
    values = []
    categories = {}
    for col in fields:
        value = record.get(col.source_path)
        key = (dataset.manifest_id, col.source_path)
        if value == SCALAR_MISSING_VALUES.get(key):
            value = None
        if col.category_part:
            if key == (AGES, "score"):
                label, code, status, variant = ages_result
                values.append(
                    {
                        "label": label,
                        "status": status,
                        "code": code,
                        "scale_id": variant.scale_id if variant else None,
                    }[col.category_part]
                )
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
        elif key == ("com.samsung.health.food_info", "metric_serving_unit"):
            values.append(value if value in ("g", "ml") else None)
        elif key == ("com.samsung.health.food_intake", "unit"):
            values.append(
                value if isinstance(value, str) and re.fullmatch(r"-1|[0-9]{1,6}", value) else None
            )
        elif key == (FITNESS_MISSION, "week"):
            values.append(
                value
                if isinstance(value, str) and re.fullmatch(r"W[0-9]{2}-[0-9]{4}", value)
                else None
            )
        elif is_measurement_number(value) and (
            key in CATEGORY_SCALES or "enum" not in SEMANTICS.get(key, {}) or type(value) is int
        ):
            values.append(value)
        else:
            values.append(None)
    if dataset.manifest_id == HEART_HEALTH_SCORE or any(value is not None for value in values):
        return (*prefix, *values)
    return None


def _nested_rows(dataset, record, record_id, since_ms, until_ms, timezone, registered, classify):
    forms = dataset.forms
    payload = measurement_payload(record, forms[0])
    if payload is None:
        return
    if forms[0].shape == "summary":
        yield from _summary_rows(forms, payload, record, record_id, since_ms, until_ms, timezone)
        return
    category_fields = [
        (form.value_key, scale)
        for form in forms
        if (scale := registered.get((dataset.manifest_id, form.field))) is not None
    ]
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            continue
        axis = item.get(forms[0].time_field or "start_time")
        end = item.get("end_time")
        if not is_epoch_millis(axis) or (
            (not is_epoch_millis(end) or end < axis or end < since_ms or axis > until_ms)
            if dataset.manifest_id == MOVEMENT
            else not since_ms <= axis <= until_ms
        ):
            continue
        projected = tuple(
            v
            if is_measurement_number(v := measurement_value(form, item.get(form.value_key)))
            else None
            for form in forms
        )
        missing_hourly = forms[0].field == HOURLY_MOVEMENT and item.get(forms[0].value_key) is None
        if category_fields or missing_hourly or any(v is not None for v in projected):
            prefix = (
                record_id,
                axis,
                datetime.fromtimestamp(axis / 1000, timezone).date().isoformat(),
                index,
            )
            if forms[0].shape == "intervals":
                prefix += (end if is_epoch_millis(end) else None,)
            if dataset.manifest_id == EXERCISE:
                prefix += (record_id,)
            elif dataset.manifest_id == RECOVERY_HEART_RATE:
                exercise_id = record.get("exercise_id")
                prefix += (
                    opaque_id(EXERCISE, exercise_id)
                    if isinstance(exercise_id, str) and exercise_id
                    else None,
                )
            categories = ()
            for key, _scale in category_fields:
                value = item.get(key)
                if dataset.manifest_id == STRESS and key == "score":
                    label, code, status = STRESS_VARIANT.classify(value)
                    categories += (label, status, STRESS_VARIANT.scale_id, code)
                else:
                    categories += classify(
                        (
                            dataset.manifest_id,
                            next(form.field for form in forms if form.value_key == key),
                        ),
                        value,
                    )
            yield (*prefix, *projected, *categories)


def _summary_rows(forms, payload, record, record_id, since_ms, until_ms, timezone):
    axis = record.get("start_time")
    if not is_epoch_millis(axis) or not since_ms <= axis <= until_ms:
        return
    for service in payload["data"]:
        if not isinstance(service, dict) or service.get("service_name") != "Myotest":
            continue
        metrics = service.get("advanced_metrics")
        if not isinstance(metrics, list):
            continue
        values = {
            metric.get("data_type"): metric.get("overall_score")
            for metric in metrics
            if isinstance(metric, dict)
        }
        projected = tuple(
            v if is_measurement_number(v := values.get(form.selector)) else None for form in forms
        )
        if any(v is not None for v in projected):
            yield (
                record_id,
                axis,
                datetime.fromtimestamp(axis / 1000, timezone).date().isoformat(),
                record_id,
                *projected,
            )
    return


def _interval_row(dataset, record, record_id, since_ms, until_ms, timezone, classify):
    start, end = record.get("start_time"), record.get("end_time")
    if (
        not is_epoch_millis(start)
        or not is_epoch_millis(end)
        or end < start
        or end < since_ms
        or start > until_ms
    ):
        return None
    if dataset.manifest_id in (ALERTED_STRESS, ALERTED_HEART_RATE):
        row = (
            record_id,
            start,
            end,
            end - start,
            datetime.fromtimestamp(start / 1000, timezone).date().isoformat(),
        )
        if dataset.manifest_id == ALERTED_HEART_RATE:
            row += tuple(
                v if is_measurement_number(v := record.get(field)) else None
                for field in ("threshold", "heart_rate", "min", "max")
            )
            tag = record.get("tag_id")
            row += (tag if type(tag) is int else None,) + classify(
                (dataset.manifest_id, "tag_id"), tag
            )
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
        row += (stage if type(stage) is int else None,) + classify(
            (dataset.manifest_id, "stage"), stage
        )
    return row


def _utc_day(value):
    if not is_epoch_millis(value) or value % 86_400_000:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _coaching_answer_codes(value):
    if not isinstance(value, str) or len(value) > 1024:
        return None
    try:
        codes = json.loads(value)
    except ValueError:
        return None
    if (
        isinstance(codes, list)
        and len(codes) <= 5
        and all(isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code) for code in codes)
    ):
        return json.dumps(codes)
    return None


def _document_row(
    dataset, record, record_id, start, end, timezone, *, session_bounds=None, exercise_linked=False
):
    def integer(key):
        value = record.get(key)
        return value if type(value) is int else None

    if dataset.name in ("sleep_coaching_sessions", "sleep_coaching_missions", "cycle_predictions"):
        return _dated_document_row(dataset, record, record_id, start, end, session_bounds, integer)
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
    if dataset.name == "exercise_heart_rate_thresholds":
        return _heart_rate_threshold_row(record, record_id, axis, day)
    if dataset.name == "exercise_hr_zone_settings":
        activity_type = record.get("exercise_id")
        return (
            record_id,
            axis,
            day,
            activity_type
            if isinstance(activity_type, str)
            and activity_type.isascii()
            and activity_type.isdecimal()
            else None,
            integer("version"),
            integer("zone_type"),
        )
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
        parent = record.get("exercise_id")
        image = record.get("__image_blob")
        return (
            record_id,
            opaque_id(EXERCISE, parent) if isinstance(parent, str) and parent else None,
            axis,
            day,
            int(isinstance(image, str) and bool(image)),
        )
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
        opaque_id(EXERCISE, parent) if exercise_linked else None,
    )


def _heart_rate_threshold_row(record, record_id, axis, day):
    source = record.get("sensing_status")
    if source is None:
        return None
    payload = decode_payload(source)
    if not isinstance(payload, dict):
        raise ValueError("Invalid sensing status")
    heart_rate = payload.get("heart_rate")
    if heart_rate is None:
        return None
    if not isinstance(heart_rate, dict):
        raise ValueError("Invalid heart rate thresholds")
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


def _dated_document_row(dataset, record, record_id, start, end, session_bounds, integer):
    if dataset.name == "sleep_coaching_sessions":
        first, last = record.get("start_date"), record.get("end_date")
        first_day, last_day = _utc_day(first), _utc_day(last)
        if first_day is None or last_day is None or last < first:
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
    if dataset.name == "sleep_coaching_missions":
        parent, day_index = record.get("session_id"), integer("day_index")
        if not isinstance(parent, str) or not parent or day_index is None or day_index < 0:
            return None
        bounds = session_bounds
        if not bounds or not all(is_epoch_millis(value) for value in bounds):
            return None
        first, last = bounds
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
    if dataset.name == "cycle_predictions":
        first = record.get("menstruation_start_date")
        dates = tuple(_utc_day(record.get(field)) for field in CYCLE_DATES)
        if dates[0] is None or not start <= first <= end:
            return None
        return (
            record_id,
            *dates,
            *(integer(field) for field in CYCLE_LENGTHS),
            integer("ovulation_status"),
            integer("is_menstrual_cycle_completed"),
        )
    return None


def document_references(dataset, record, start, end, timezone):
    """Find related documents needed to project a record, after validating its anchor."""
    if dataset.name == "sleep_coaching_missions":
        parent, day_index = record.get("session_id"), record.get("day_index")
        if isinstance(parent, str) and parent and type(day_index) is int and day_index >= 0:
            return parent, None
    elif dataset.name == "best_records":
        parent, axis = record.get("source_id"), record.get("date")
        if is_epoch_millis(axis) and start <= axis <= end:
            datetime.fromtimestamp(axis / 1000, timezone)
            if isinstance(parent, str) and parent:
                return None, parent
    return None, None


def project_record(
    dataset,
    record,
    record_id,
    since_ms,
    until_ms,
    start,
    end,
    timezone,
    registered,
    classify,
    *,
    session_bounds=None,
    exercise_linked=False,
):
    """Project one decoded record and report any observed AGEs scale variant."""
    if dataset.source == "document":
        row = _document_row(
            dataset,
            record,
            record_id,
            start,
            end,
            timezone,
            session_bounds=session_bounds,
            exercise_linked=exercise_linked,
        )
        if row is not None:
            yield row, None
    elif dataset.source == "relative":
        start_time = record.get(RELATIVE_TABLES[(dataset.manifest_id, dataset.name)].anchor_source)
        if dataset.time_axis == "utc_midnight_date":
            day = _utc_day(start_time)
            if day is None or not start <= start_time <= end:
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
    elif dataset.source == "interval":
        row = _interval_row(dataset, record, record_id, since_ms, until_ms, timezone, classify)
        if row is not None:
            yield row, None
    elif dataset.source is None:
        ages_result = resolve_ages(record) if dataset.manifest_id == AGES else None
        row = _scalar_row(
            dataset, record, record_id, since_ms, until_ms, timezone, ages_result, classify
        )
        if row is not None:
            yield row, ages_result[3] if ages_result is not None else None
    else:
        for row in _nested_rows(
            dataset, record, record_id, since_ms, until_ms, timezone, registered, classify
        ):
            yield row, None

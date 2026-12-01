"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .cache import HealthCache
from .exceptions import SamsungHealthCloudError
from .grouped_analysis import utc_date_bounds
from .metric_discovery import (
    field_selection_policy,
    load_registry,
    metric_unit,
    metric_unit_status,
    unit_status,
)
from .metric_forms import (
    AGES,
    ALERTED_HEART_RATE,
    DESCRIBED_FORMS,
    EXERCISE,
    FITNESS_MISSION,
    FORMS,
    HEART_HEALTH_SCORE,
    RECOVERY_HEART_RATE,
    SCALAR_TIME_FIELDS,
    SLEEP_COACHING_MISSION,
    SLEEP_COACHING_SESSION,
    STRESS,
    VITALS,
    _instant,
    _number,
    measurement_payload,
    metric_form,
)
from .metric_scales import STRESS_VARIANT, resolve_ages
from .myotest_source import iter_myotest_workouts
from .projection_limits import MAX_BYTES, MAX_DOCUMENTS
from .relative_rows import RELATIVE_TABLES, relative_rows
from .samsung_field_dictionary import CATEGORY_SCALES, MYOTEST_OVERALL, MYOTEST_SCORE, CategoryScale
from .scale_catalog import catalog_rows, category_values, scale_id, scales
from .semantics import (
    ENERGY_SCORE,
    EXERCISE_MAX_HEART_RATE,
    SCALAR_MISSING_VALUES,
    SEMANTICS,
    SLEEP_COMBINED,
)

_NUMERIC = {"float", "double", "integer", "int", "long", "short", "number"}
_INTEGER = {"integer", "int", "long", "short"}
_SLEEP = "com.samsung.health.sleep"
_SLEEP_STAGE = "com.samsung.health.sleep_stage"
_MOVEMENT = "com.samsung.health.movement"
_ALERTED_STRESS = "com.samsung.shealth.alerted_stress"
_DOCUMENT_TIME_FILTERS = {
    "best_records": "json_extract(envelope_json, '$.data.date') BETWEEN ? AND ?",
    "cycle_predictions": "json_extract(envelope_json, '$.data.menstruation_start_date') BETWEEN ? AND ?",
    "sleep_coaching_sessions": (
        "json_extract(envelope_json, '$.data.end_date') >= ?"
        " AND json_extract(envelope_json, '$.data.start_date') <= ?"
    ),
    "sleep_coaching_missions": f"""
        EXISTS (
            SELECT 1 FROM documents AS session
            WHERE session.manifest_id = '{SLEEP_COACHING_SESSION}'
              AND session.document_id = json_extract(documents.envelope_json, '$.data.session_id')
              AND json_valid(session.envelope_json)
              AND json_extract(session.envelope_json, '$.data.end_date') >= ?
              AND json_extract(session.envelope_json, '$.data.start_date') <= ?
        )
    """,
}
_SQL_ONLY_FIELDS = {
    ("com.samsung.health.food_info", "metric_serving_amount"),
    ("com.samsung.health.food_intake", "amount"),
    ("com.samsung.health.antioxidant", "level"),
    ("com.samsung.shealth.step_daily_trend", "source_type"),
    *(
        ("com.samsung.shealth.exercise.hr_zone", field)
        for field in ("max_hr_custom", "max_hr_auto", "at", "ant")
    ),
}


@dataclass(frozen=True)
class SqlColumn:
    name: str
    sql_type: str
    source_path: str | None = None
    unit: str | None = None
    enum: dict[int, str] | None = None
    meaning: str | None = None
    category_part: str | None = None
    unit_status: str | None = None

    def describe(self) -> dict:
        result = {
            "name": self.name,
            "type": self.sql_type,
            "source_path": self.source_path,
            "unit": self.unit,
        }
        if self.sql_type in ("INTEGER", "REAL"):
            result["unit_status"] = self.unit_status or unit_status(
                self.unit, categorical=self.enum is not None
            )
        if self.enum is not None:
            result["enum"] = self.enum
        if self.meaning is not None:
            result["meaning"] = self.meaning
        return result


@dataclass(frozen=True)
class SqlDataset:
    manifest_id: str
    name: str
    columns: tuple[SqlColumn, ...]
    time_axis: str
    source: str | None = None
    forms: tuple = ()

    def describe(self) -> dict:
        return {
            "name": self.name,
            "manifest_id": None if self.source == "scale_categories" else self.manifest_id,
            **(
                {"manifest_ids": sorted({key[0] for key in scales()})}
                if self.source == "scale_categories"
                else {}
            ),
            "time_basis": self.time_axis,
            "time_axis": self.time_axis,
            "columns": [column.describe() for column in self.columns],
        }


_CYCLE_DATES = (
    "menstruation_start_date",
    "menstruation_end_date",
    "fertile_window_start_date",
    "fertile_window_end_date",
    "ovulation_date",
    "original_period_prediction_date",
    "previous_menstruation_start_date",
    "previous_menstruation_end_date",
    "next_menstruation_start_date",
    "next_menstruation_end_date",
)
_CYCLE_LENGTHS = ("period", "cycle", "avg_cycle_days", "avg_period_days", "latest_shift_days")

_DOCUMENT_TABLES = {
    "com.samsung.shealth.exercise.route": (
        "com_samsung_shealth_exercise_route_scalars",
        "instant",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn(
                "saved_at_ms", "INTEGER", "create_time", "ms_since_epoch", meaning="Route save time"
            ),
            SqlColumn("day", "TEXT"),
            SqlColumn("distance", "REAL", "distance", "m"),
            SqlColumn("duration", "REAL", "duration", "ms"),
            SqlColumn("altitude_gain", "REAL", "altitude_gain", "m"),
            SqlColumn("altitude_loss", "REAL", "altitude_loss", "m"),
            SqlColumn("mean_grade", "REAL", "mean_grade", "%"),
        ),
    ),
    "com.samsung.shealth.cycle.prediction": (
        "cycle_predictions",
        "utc_date",
        (
            SqlColumn("record_id", "TEXT"),
            *(
                SqlColumn(
                    field.removesuffix("_date") + "_day", "TEXT", field, meaning="UTC calendar date"
                )
                for field in _CYCLE_DATES
            ),
            *(SqlColumn(field, "INTEGER", field, unit="day") for field in _CYCLE_LENGTHS),
            SqlColumn(
                "ovulation_status",
                "INTEGER",
                "ovulation_status",
                enum={
                    1: "confirmed",
                    2: "not confirmed",
                    3: "waiting",
                    4: "prediction",
                    5: "ovulation day",
                    6: "anovulatory",
                },
            ),
            SqlColumn(
                "is_menstrual_cycle_completed",
                "INTEGER",
                "is_menstrual_cycle_completed",
                enum={100: "completed", 200: "not completed"},
            ),
        ),
    ),
    "com.samsung.shealth.best_records": (
        "best_records",
        "instant",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("time_ms", "INTEGER", "date", "ms_since_epoch", meaning="Achievement time"),
            SqlColumn("day", "TEXT"),
            SqlColumn("record_type", "INTEGER", "type", meaning="Record type; codes are unknown"),
            SqlColumn(
                "extra_type", "INTEGER", "extra_type", meaning="Context type; codes are unknown"
            ),
            SqlColumn(
                "value",
                "REAL",
                "value",
                meaning="Record value; unit depends on type and is unknown",
            ),
            SqlColumn(
                "workout_id",
                "TEXT",
                meaning="Linked exercise when source_id identifies an exercise",
            ),
        ),
    ),
    SLEEP_COACHING_SESSION: (
        "sleep_coaching_sessions",
        "utc_date",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("start_day", "TEXT", "start_date", meaning="UTC calendar date"),
            SqlColumn("end_day", "TEXT", "end_date", meaning="UTC calendar date"),
            SqlColumn("session_type", "INTEGER", "type"),
            SqlColumn("mission_count", "INTEGER", "mission_count"),
            SqlColumn("goal_code", "INTEGER", "goal"),
            SqlColumn("motivation_code", "INTEGER", "motivation"),
            SqlColumn("latest_level", "INTEGER", "latest_level"),
            SqlColumn(
                "final_report_status",
                "INTEGER",
                "is_report_read",
                enum={0: "not published", 1: "unread", 2: "read"},
            ),
        ),
    ),
    SLEEP_COACHING_MISSION: (
        "sleep_coaching_missions",
        "utc_date",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("session_id", "TEXT", meaning="Join to sleep_coaching_sessions.record_id"),
            SqlColumn("day", "TEXT", meaning="UTC session start date plus day_index"),
            SqlColumn("day_index", "INTEGER", "day_index", meaning="Zero-based session day"),
            SqlColumn("mission_code", "TEXT", "mission_id"),
            SqlColumn("is_done", "INTEGER", "is_done", enum={0: "no", 1: "yes"}),
            SqlColumn("priority", "INTEGER", "priority"),
            SqlColumn("is_key_habit", "INTEGER", "is_key_habit", enum={0: "no", 1: "yes"}),
            SqlColumn("selected_option", "INTEGER", "selected_option"),
            SqlColumn(
                "time_tag",
                "INTEGER",
                "time_tag",
                enum={0: "after waking", 1: "morning", 2: "daytime", 3: "evening", 4: "before bed"},
            ),
            SqlColumn(
                "answer_codes", "TEXT", "answer", meaning="JSON array of Samsung answer codes"
            ),
        ),
    ),
    "com.samsung.shealth.exercise.photo": (
        "exercise_photos",
        "instant",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("workout_id", "TEXT"),
            SqlColumn("time_ms", "INTEGER", "start_time", "ms_since_epoch"),
            SqlColumn("day", "TEXT"),
            SqlColumn("has_image", "INTEGER", meaning="Image payload is present"),
        ),
    ),
    "com.samsung.shealth.mood": (
        "mood_entries",
        "instant",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("time_ms", "INTEGER", "start_time", "ms_since_epoch"),
            SqlColumn("day", "TEXT"),
            SqlColumn("mood_type", "INTEGER", "mood_type", meaning="Mood type; codes are unknown"),
            SqlColumn(
                "is_ai_generated",
                "INTEGER",
                "is_ai_generated",
                meaning="AI-generated indicator; codes are unknown",
            ),
        ),
    ),
}

_NON_MEASUREMENT_COLUMNS = {
    "best_records": {"record_type", "extra_type"},
    "sleep_coaching_sessions": {"session_type", "goal_code", "motivation_code"},
    "sleep_coaching_missions": {"day_index", "selected_option"},
    "exercise_photos": {"has_image"},
    "mood_entries": {"mood_type", "is_ai_generated"},
    "running_dynamics_points": {
        "service_index",
        "series_index",
        "point_index",
        "source_version",
        "score",
    },
    "running_dynamics_ratings": {
        "service_index",
        "series_index",
        "source_version",
        "overall_score",
    },
    "exercise_laps": {"service_index", "point_index"},
    "ecg_samples": {"sample_index"},
    "stress_calibration_bins": {"bin_index", "histogram_version"},
}


def _table_prefix(manifest_id: str) -> str:
    # Keep the full namespace to prevent collisions between unrelated Samsung manifests.
    return manifest_id.replace(".", "_")


def _category_columns(manifest, field, column_name):
    scale = scales().get((manifest, field))
    if scale is None:
        return ()
    extra = (
        SqlColumn(column_name + "_scale_id", "TEXT", field, category_part="scale_id"),
        SqlColumn(column_name + "_category_code", "TEXT", field, category_part="code"),
    )
    return (
        SqlColumn(
            column_name + "_category",
            "TEXT",
            field,
            meaning=f"{scale.name} revision {scale.revision}",
            category_part="label",
        ),
        SqlColumn(
            column_name + "_status",
            "TEXT",
            field,
            meaning="rated, missing, unknown or invalid",
            category_part="status",
        ),
    ) + extra


def sql_datasets(
    cache: HealthCache, cache_path: Path, *, manifest_id: str | None = None
) -> dict[str, SqlDataset]:
    schemas, _ = load_registry(cache_path)
    names = {item.manifest_id for item in cache.load()}
    if manifest_id is not None:
        names &= {manifest_id}
    result = {}
    for mid in sorted(names):
        prefix = _table_prefix(mid)
        if mid in _DOCUMENT_TABLES:
            name, axis, columns = _DOCUMENT_TABLES[mid]
            result[name] = SqlDataset(mid, name, columns, axis, "document")
        for (manifest, name), spec in RELATIVE_TABLES.items():
            if manifest != mid:
                continue
            cols = (
                SqlColumn("record_id", "TEXT"),
                SqlColumn(spec.anchor_label, "INTEGER", spec.anchor_source, "ms_since_epoch"),
                SqlColumn("day", "TEXT"),
            )
            if mid == EXERCISE:
                cols += (SqlColumn("workout_id", "TEXT"),)
            cols += tuple(SqlColumn(*column) for column in spec.columns)
            if name in ("running_dynamics_points", "running_dynamics_ratings"):
                category_prefix = "score" if name.endswith("points") else "overall_score"
                cols += (
                    SqlColumn(category_prefix + "_scale_id", "TEXT"),
                    SqlColumn(category_prefix + "_category_code", "TEXT"),
                )
            result[name] = SqlDataset(mid, name, cols, "relative", "relative")
        if mid in (_SLEEP, _SLEEP_STAGE, _ALERTED_STRESS, ALERTED_HEART_RATE):
            name = prefix + "_intervals"
            cols = (
                SqlColumn("record_id", "TEXT"),
                SqlColumn("time_ms", "INTEGER", "start_time", "ms_since_epoch"),
                SqlColumn("end_time_ms", "INTEGER", "end_time", "ms_since_epoch"),
                SqlColumn("duration_ms", "INTEGER", unit="ms"),
                SqlColumn("day", "TEXT"),
            )
            if mid not in (_ALERTED_STRESS, ALERTED_HEART_RATE):
                cols += (SqlColumn("sleep_id", "TEXT"),)
            if mid == ALERTED_HEART_RATE:
                cols += tuple(
                    SqlColumn(field, "REAL", field, "bpm")
                    for field in ("threshold", "heart_rate", "min", "max")
                )
                cols += (
                    SqlColumn(
                        "alert_type", "INTEGER", "tag_id", enum=scales()[(mid, "tag_id")].labels
                    ),
                    *_category_columns(mid, "tag_id", "alert_type"),
                )
            if mid == _SLEEP_STAGE:
                cols += (
                    SqlColumn("stage", "INTEGER", "stage", enum=SEMANTICS[(mid, "stage")]["enum"]),
                    *_category_columns(mid, "stage", "stage"),
                )
            result[name] = SqlDataset(mid, name, cols, "instant", "interval")
        fields = []
        scalar_schema = {}
        for item in schemas.get(mid, {}).get("fields", []):
            path = item.get("path")
            if not isinstance(path, list) or len(path) != 1 or not isinstance(path[0], str):
                continue
            scalar_schema[path[0]] = item
        if mid == "com.samsung.health.food_info":
            scalar_schema.setdefault("metric_serving_amount", {"type": "float"})
            scalar_schema.setdefault("metric_serving_unit", {"type": "text"})
        elif mid == "com.samsung.health.food_intake":
            scalar_schema.setdefault("amount", {"type": "float"})
            scalar_schema.setdefault("unit", {"type": "text"})
        if mid == "com.samsung.shealth.calories_burned":
            scalar_schema.setdefault("total_exercise_calories", {"type": "float"})
        if mid == "com.samsung.health.step_count":
            for field in ("run_step", "walk_step"):
                scalar_schema.setdefault(field, {"type": "int"})
        for manifest, field in scales():
            if manifest == mid and "." not in field:
                scalar_schema.setdefault(field, {})
        for field, item in scalar_schema.items():
            kind = str(item.get("type", "")).lower()
            if (mid, field) in {
                ("com.samsung.health.food_info", "metric_serving_unit"),
                ("com.samsung.health.food_intake", "unit"),
            }:
                fields.append(
                    SqlColumn(field, "TEXT", field, meaning=SEMANTICS[mid, field]["meaning"])
                )
                continue
            if (mid, field, kind) == (FITNESS_MISSION, "week", "text"):
                fields.append(
                    SqlColumn("week", "TEXT", "week", meaning="Week label supplied by Samsung")
                )
                continue
            if mid == _SLEEP_STAGE and field == "stage":
                continue
            scale = scales().get((mid, field))
            categorical = isinstance(scale, CategoryScale) or "enum" in SEMANTICS.get(
                (mid, field), {}
            )
            if (kind not in _NUMERIC and not categorical and scale is None) or (
                field_selection_policy(mid, field, schemas) == "invalid"
                and (mid, field) not in _SQL_ONLY_FIELDS
                and (mid, field) not in CATEGORY_SCALES
            ):
                continue
            unit = metric_unit(mid, field, item)
            fields.extend(_category_columns(mid, field, field))
            fields.append(
                SqlColumn(
                    field,
                    "INTEGER" if kind in _INTEGER or categorical else "REAL",
                    field,
                    unit,
                    SEMANTICS.get((mid, field), {}).get("enum"),
                    SEMANTICS.get((mid, field), {}).get("meaning")
                    if mid
                    in (
                        ENERGY_SCORE,
                        SLEEP_COMBINED,
                        EXERCISE_MAX_HEART_RATE,
                        VITALS,
                        "com.samsung.health.advanced_glycation_endproduct",
                        "com.samsung.health.step_count",
                        "com.samsung.health.floors_climbed",
                        "com.samsung.shealth.tracker.pedometer_day_summary",
                        "com.samsung.shealth.activity.day_summary",
                        "com.samsung.shealth.calories_burned",
                        "com.samsung.shealth.exercise.hr_zone",
                        "com.samsung.health.food_info",
                        "com.samsung.health.food_intake",
                    )
                    or (mid == EXERCISE and field in ("mean_cadence", "max_cadence"))
                    else None,
                    unit_status=metric_unit_status(mid, field, unit),
                )
            )
        if fields and mid != "com.samsung.shealth.exercise.route":
            basis = metric_form(mid, fields[0].name).time_basis
            axis = "day" if basis != "instant" else "instant"
            cols = (
                SqlColumn("record_id", "TEXT"),
                SqlColumn(
                    "day" if axis == "day" else "time_ms",
                    "TEXT" if axis == "day" else "INTEGER",
                    source_path=SCALAR_TIME_FIELDS.get(mid) if axis == "instant" else None,
                    unit=None if axis == "day" else "ms_since_epoch",
                ),
            ) + tuple(sorted(fields, key=lambda col: col.name))
            if axis == "instant":
                cols = cols[:2] + (SqlColumn("day", "TEXT"),) + cols[2:]
            name = prefix + "_scalars"
            result[name] = SqlDataset(mid, name, cols, basis)
        groups = {}
        for (name, _), form in sorted(FORMS.items()):
            if name == mid:
                key = (form.source, form.shape, form.collection_path, form.time_field)
                groups.setdefault(key, []).append(form)
        if mid == _MOVEMENT:
            form = DESCRIBED_FORMS[(mid, "binning_data.activity_level")]
            groups[(form.source, form.shape, form.collection_path, form.time_field)] = [form]
        for (source, shape, collection, time_field), forms in groups.items():
            if mid == "com.samsung.shealth.stress" and source == "binning_data":
                name = "stress_points"
            elif mid == EXERCISE and source == "live_data":
                name = "exercise_points"
            else:
                name = f"{prefix}_{source}_{'summaries' if shape == 'summary' else 'points'}"
                if collection:
                    name += "_" + collection
                if time_field:
                    name += "_" + time_field
            cols = [
                SqlColumn("record_id", "TEXT"),
                SqlColumn("time_ms", "INTEGER", unit="ms_since_epoch"),
            ]
            cols.append(SqlColumn("day", "TEXT"))
            if shape != "summary":
                cols.append(SqlColumn("point_index", "INTEGER", unit_status="not_applicable"))
            if shape == "intervals":
                cols.append(SqlColumn("end_time_ms", "INTEGER", "end_time", "ms_since_epoch"))
            if mid in (EXERCISE, RECOVERY_HEART_RATE):
                cols.append(SqlColumn("workout_id", "TEXT"))
            for form in forms:
                column_name = form.selector if shape == "summary" else form.value_key
                declared = next(
                    (
                        item
                        for item in schemas.get(mid, {}).get("fields", [])
                        if item.get("path") == form.field.split(".")
                    ),
                    None,
                )
                unit = metric_unit(mid, form.field, declared)
                cols.append(
                    SqlColumn(
                        column_name,
                        "REAL",
                        form.field,
                        unit,
                        meaning=SEMANTICS.get((mid, form.field), {}).get("meaning"),
                        unit_status=metric_unit_status(mid, form.field, unit),
                    )
                )
            if shape != "summary":
                for form in forms:
                    cols.extend(_category_columns(mid, form.field, form.value_key))
            result[name] = SqlDataset(mid, name, tuple(cols), "instant", source, tuple(forms))
    if names & {key[0] for key in scales()}:
        columns = (
            "scale_id",
            "manifest_id",
            "field",
            "input_basis",
            "category_code",
            "label",
            "label_ru",
            "lower_bound",
            "upper_bound",
            "lower_inclusive",
            "upper_inclusive",
            "unit",
            "source",
            "revision",
            "color_light",
            "color_dark",
            "source_version",
        )
        types = ("TEXT",) * 7 + (
            "REAL",
            "REAL",
            "INTEGER",
            "INTEGER",
            "TEXT",
            "TEXT",
            "INTEGER",
            "TEXT",
            "TEXT",
            "INTEGER",
        )
        result["metric_scale_categories"] = SqlDataset(
            AGES,
            "metric_scale_categories",
            tuple(SqlColumn(name, kind) for name, kind in zip(columns, types, strict=True)),
            "none",
            "scale_categories",
        )
    for name, dataset in result.items():
        non_measurements = _NON_MEASUREMENT_COLUMNS.get(name, set())
        result[name] = replace(
            dataset,
            columns=tuple(
                replace(column, unit_status="not_applicable")
                if column.name in non_measurements
                else column
                for column in dataset.columns
            ),
        )
    return result


def _opaque(mid: str, document_id: str) -> str:
    return hashlib.sha256((mid + "\0" + document_id).encode()).hexdigest()


def _scalar_row(dataset, record, record_id, since_ms, until_ms, timezone, ages_result, classify):
    basis = dataset.time_axis
    raw_time = record.get(
        SCALAR_TIME_FIELDS.get(dataset.manifest_id, "start_time")
        if basis == "instant"
        else "day_time"
    )
    if not _instant(raw_time) or (basis == "utc_midnight_date" and raw_time % 86_400_000):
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
        elif _number(value) and (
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
        axis = record.get("start_time")
        if not _instant(axis) or not since_ms <= axis <= until_ms:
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
                v if _number(v := values.get(form.selector)) else None for form in forms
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
        if not _instant(axis) or (
            (not _instant(end) or end < axis or end < since_ms or axis > until_ms)
            if dataset.manifest_id == _MOVEMENT
            else not since_ms <= axis <= until_ms
        ):
            continue
        projected = tuple(v if _number(v := item.get(form.value_key)) else None for form in forms)
        if category_fields or any(v is not None for v in projected):
            prefix = (
                record_id,
                axis,
                datetime.fromtimestamp(axis / 1000, timezone).date().isoformat(),
                index,
            )
            if forms[0].shape == "intervals":
                prefix += (end if _instant(end) else None,)
            if dataset.manifest_id == EXERCISE:
                prefix += (record_id,)
            elif dataset.manifest_id == RECOVERY_HEART_RATE:
                exercise_id = record.get("exercise_id")
                prefix += (
                    _opaque(EXERCISE, exercise_id)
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


def _interval_row(dataset, record, record_id, since_ms, until_ms, timezone, classify):
    start, end = record.get("start_time"), record.get("end_time")
    if (
        not _instant(start)
        or not _instant(end)
        or end < start
        or end < since_ms
        or start > until_ms
    ):
        return None
    if dataset.manifest_id in (_ALERTED_STRESS, ALERTED_HEART_RATE):
        row = (
            record_id,
            start,
            end,
            end - start,
            datetime.fromtimestamp(start / 1000, timezone).date().isoformat(),
        )
        if dataset.manifest_id == ALERTED_HEART_RATE:
            row += tuple(
                v if _number(v := record.get(field)) else None
                for field in ("threshold", "heart_rate", "min", "max")
            )
            tag = record.get("tag_id")
            row += (tag if type(tag) is int else None,) + classify(
                (dataset.manifest_id, "tag_id"), tag
            )
        return row
    sleep_id = record_id
    if dataset.manifest_id == _SLEEP_STAGE:
        parent = record.get("sleep_id")
        sleep_id = _opaque(_SLEEP, parent) if isinstance(parent, str) and parent else None
    row = (
        record_id,
        start,
        end,
        end - start,
        datetime.fromtimestamp(start / 1000, timezone).date().isoformat(),
        sleep_id,
    )
    if dataset.manifest_id == _SLEEP_STAGE:
        stage = record.get("stage")
        row += (stage if type(stage) is int else None,) + classify(
            (dataset.manifest_id, "stage"), stage
        )
    return row


def _utc_day(value):
    if not _instant(value) or value % 86_400_000:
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


def _document_row(db, dataset, record, record_id, start, end, timezone):
    def integer(key):
        value = record.get(key)
        return value if type(value) is int else None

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
        bounds = db.execute(
            "SELECT json_extract(envelope_json, '$.data.start_date'), "
            "json_extract(envelope_json, '$.data.end_date') FROM documents "
            "WHERE manifest_id = ? AND document_id = ? AND json_valid(envelope_json)",
            (SLEEP_COACHING_SESSION, parent),
        ).fetchone()
        if not bounds or not all(_instant(value) for value in bounds):
            return None
        first, last = bounds
        day_ms = first + day_index * 86_400_000
        day = _utc_day(day_ms)
        if day is None or not start <= day_ms <= min(end, last):
            return None
        code = record.get("mission_id")
        return (
            record_id,
            _opaque(SLEEP_COACHING_SESSION, parent),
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
        dates = tuple(_utc_day(record.get(field)) for field in _CYCLE_DATES)
        if dates[0] is None or not start <= first <= end:
            return None
        return (
            record_id,
            *dates,
            *(integer(field) for field in _CYCLE_LENGTHS),
            integer("ovulation_status"),
            integer("is_menstrual_cycle_completed"),
        )
    axis_field = (
        "date"
        if dataset.name == "best_records"
        else "create_time"
        if dataset.name == "com_samsung_shealth_exercise_route_scalars"
        else "start_time"
    )
    axis = record.get(axis_field)
    if not _instant(axis) or not start <= axis <= end:
        return None
    day = datetime.fromtimestamp(axis / 1000, timezone).date().isoformat()
    if dataset.name == "com_samsung_shealth_exercise_route_scalars":
        return (
            record_id,
            axis,
            day,
            *(
                value if _number(value := record.get(field)) else None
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
            _opaque(EXERCISE, parent) if isinstance(parent, str) and parent else None,
            axis,
            day,
            int(isinstance(image, str) and bool(image)),
        )
    if dataset.name == "mood_entries":
        return (record_id, axis, day, integer("mood_type"), integer("is_ai_generated"))
    parent = record.get("source_id")
    linked = (
        isinstance(parent, str)
        and bool(parent)
        and db.execute(
            "SELECT 1 FROM documents WHERE manifest_id = ? AND document_id = ?", (EXERCISE, parent)
        ).fetchone()
    )
    value = record.get("value")
    return (
        record_id,
        axis,
        day,
        integer("type"),
        integer("extra_type"),
        value if _number(value) else None,
        _opaque(EXERCISE, parent) if linked else None,
    )


@contextmanager
def dataset_rows(
    cache: HealthCache,
    datasets: tuple[SqlDataset, ...],
    *,
    since_ms: int,
    until_ms: int,
    timezone: ZoneInfo,
    deadline: float,
    unreadable: dict[str, int],
    ages_dataset: SqlDataset | None = None,
):
    """Stream selected tables from one read-only snapshot, within shared input budgets."""
    db = sqlite3.connect(
        cache.path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=max(0, min(1, deadline - time.monotonic())),
    )
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        db.execute("BEGIN")
        db.execute("SELECT count(*) FROM manifests").fetchone()
        count = size = 0

        def check_document(length):
            nonlocal count, size
            if time.monotonic() >= deadline:
                raise SamsungHealthCloudError("SQL projection deadline exceeded")
            count += 1
            size += length
            if count > MAX_DOCUMENTS or size > MAX_BYTES:
                raise SamsungHealthCloudError("SQL projection input budget exceeded")

        registered = scales()
        identifiers = {
            key: scale_id(key, scale) for key, scale in registered.items() if key != (AGES, "score")
        }

        def classify(key, value, version=None):
            return category_values(
                key, registered[key], value, version, identifier=identifiers[key]
            )

        variants = (
            {STRESS_VARIANT.scale_id: STRESS_VARIANT}
            if STRESS in {d.manifest_id for d in datasets}
            or any(d.name == "metric_scale_categories" for d in datasets)
            else {}
        )

        def raw_rows(dataset):
            start, end = (
                utc_date_bounds(since_ms, until_ms, timezone)
                if dataset.time_axis in ("utc_date", "utc_midnight_date")
                else (since_ms, until_ms)
            )
            if dataset.name in ("running_dynamics_points", "running_dynamics_ratings"):

                def on_unreadable():
                    unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1

                for document_id, start_time, points, ratings in iter_myotest_workouts(
                    db,
                    since_ms=start,
                    until_ms=end,
                    check_document=check_document,
                    on_unreadable=on_unreadable,
                ):
                    record_id = _opaque(dataset.manifest_id, document_id)
                    try:
                        day = datetime.fromtimestamp(start_time / 1000, timezone).date().isoformat()
                    except (ValueError, OverflowError, OSError):
                        on_unreadable()
                        continue
                    for row in points if dataset.name == "running_dynamics_points" else ratings:
                        key = (
                            EXERCISE,
                            MYOTEST_SCORE if dataset.name.endswith("points") else MYOTEST_OVERALL,
                        )
                        value = row.score if dataset.name.endswith("points") else row.overall_score
                        _, _, sid, code = classify(key, value, row.source_version)
                        yield (record_id, start_time, day, record_id, *row, sid, code)
                return
            if dataset.manifest_id == ALERTED_HEART_RATE and dataset.forms:
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ?",
                    (dataset.manifest_id,),
                )
            elif condition := _DOCUMENT_TIME_FILTERS.get(dataset.name):
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND json_valid(envelope_json) AND "
                    + condition,
                    (dataset.manifest_id, start, end),
                )
            elif dataset.name == "com_samsung_shealth_exercise_route_scalars":
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND create_time BETWEEN ? AND ?",
                    (dataset.manifest_id, start, end),
                )
            elif dataset.name in ("exercise_photos", "mood_entries"):
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND start_time BETWEEN ? AND ?",
                    (dataset.manifest_id, start, end),
                )
            else:
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND end_time >= ? AND start_time <= ?",
                    (dataset.manifest_id, start, end),
                )
            for document_id, length in cursor:
                check_document(length)
                key = (dataset.manifest_id, document_id)
                envelope = db.execute(
                    "SELECT envelope_json FROM documents WHERE manifest_id = ? AND document_id = ?",
                    key,
                ).fetchone()[0]
                try:
                    record = json.loads(envelope).get("data")
                    if not isinstance(record, dict):
                        raise ValueError("Invalid record")
                    record_id = _opaque(dataset.manifest_id, document_id)
                    if dataset.source == "document":
                        row = _document_row(db, dataset, record, record_id, start, end, timezone)
                        if row is not None:
                            yield row
                    elif dataset.source == "relative":
                        start_time = record.get(
                            RELATIVE_TABLES[(dataset.manifest_id, dataset.name)].anchor_source
                        )
                        if not _instant(start_time) or not since_ms <= start_time <= until_ms:
                            continue
                        prefix = (
                            record_id,
                            start_time,
                            datetime.fromtimestamp(start_time / 1000, timezone).date().isoformat(),
                        )
                        if dataset.manifest_id == EXERCISE:
                            prefix += (record_id,)
                        for row in relative_rows(dataset.name, record):
                            yield (*prefix, *row)
                    elif dataset.source == "interval":
                        row = _interval_row(
                            dataset, record, record_id, since_ms, until_ms, timezone, classify
                        )
                        if row is not None:
                            yield row
                    elif dataset.source is None:
                        ages_result = resolve_ages(record) if dataset.manifest_id == AGES else None
                        row = _scalar_row(
                            dataset,
                            record,
                            record_id,
                            since_ms,
                            until_ms,
                            timezone,
                            ages_result,
                            classify,
                        )
                        if row is not None:
                            if ages_result is not None and ages_result[3] is not None:
                                variant = ages_result[3]
                                variants[variant.scale_id] = variant
                            yield row
                    else:
                        yield from _nested_rows(
                            dataset,
                            record,
                            record_id,
                            since_ms,
                            until_ms,
                            timezone,
                            registered,
                            classify,
                        )
                except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
                    unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1

        ages_name = "com_samsung_health_advanced_glycation_endproduct_scalars"
        age_dataset = next((d for d in datasets if d.name == ages_name), None)
        if age_dataset is None and any(d.name == "metric_scale_categories" for d in datasets):
            age_dataset = ages_dataset
        age_rows = None

        def prepare_ages():
            nonlocal age_rows
            if age_rows is None:
                age_rows = list(raw_rows(age_dataset)) if age_dataset else []

        def rows(dataset):
            if dataset.name == "metric_scale_categories":
                prepare_ages()
                return iter(
                    [
                        *catalog_rows(),
                        *(
                            (*row, None)
                            for variant in variants.values()
                            if variant is not STRESS_VARIANT
                            for row in variant.rows()
                        ),
                    ]
                )
            if dataset.name == ages_name and any(
                d.name == "metric_scale_categories" for d in datasets
            ):
                prepare_ages()
                return iter(age_rows)
            return raw_rows(dataset)

        yield {dataset.name: rows(dataset) for dataset in datasets}
    except sqlite3.OperationalError as exc:
        if time.monotonic() >= deadline:
            raise SamsungHealthCloudError("SQL projection deadline exceeded") from exc
        raise
    finally:
        db.close()

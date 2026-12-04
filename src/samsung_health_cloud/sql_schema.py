"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import cast

from .metric_definitions import (
    Registry,
    RegistryField,
    field_selection_policy,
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
    HEART_RATE_THRESHOLD_MODES,
    HEART_RATE_THRESHOLDS,
    RECOVERY_HEART_RATE,
    SCALAR_TIME_FIELDS,
    SLEEP_COACHING_MISSION,
    SLEEP_COACHING_SESSION,
    VITALS,
    MetricForm,
    metric_form,
)
from .relative_rows import RELATIVE_TABLES
from .samsung_field_dictionary import CATEGORY_SCALES, CategoryScale
from .scale_catalog import scales
from .semantics import (
    ENERGY_SCORE,
    EXERCISE_MAX_HEART_RATE,
    SEMANTICS,
    SLEEP_COMBINED,
)

FormKey = tuple[str, str, str | None, str | None]

_NUMERIC = {"float", "double", "integer", "int", "long", "short", "number"}
_INTEGER = {"integer", "int", "long", "short"}
SLEEP = "com.samsung.health.sleep"
SLEEP_STAGE = "com.samsung.health.sleep_stage"
MOVEMENT = "com.samsung.health.movement"
ALERTED_STRESS = "com.samsung.shealth.alerted_stress"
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
    enum: Mapping[int, str] | Mapping[float, str] | None = None
    meaning: str | None = None
    category_part: str | None = None
    unit_status: str | None = None

    def describe(self) -> dict[str, object]:
        result: dict[str, object] = {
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


_SOURCE_COLUMNS = (
    SqlColumn(
        "source_app_id", "TEXT", "pkg_name", meaning="Android app that wrote the Samsung record"
    ),
    SqlColumn(
        "reported_source_app_id",
        "TEXT",
        "source_pkg_name",
        meaning="Original source package separately reported by Samsung, when present",
    ),
    SqlColumn(
        "source_device_key",
        "TEXT",
        "deviceuuid",
        meaning="Stable pseudonym for the device associated with this Samsung record",
    ),
    SqlColumn(
        "source_device_model", "TEXT", meaning="Device model from a matched Samsung device profile"
    ),
)


@dataclass(frozen=True)
class SqlDataset:
    manifest_id: str
    name: str
    payload_columns: tuple[SqlColumn, ...]
    time_axis: str
    source: str | None = None
    forms: tuple[MetricForm, ...] = ()
    binary_fields: frozenset[str] = frozenset()

    @property
    def columns(self) -> tuple[SqlColumn, ...]:
        if self.source == "scale_categories":
            return self.payload_columns
        return (*self.payload_columns, *_SOURCE_COLUMNS)

    def describe(self) -> dict[str, object]:
        return {
            "name": self.name,
            "manifest_id": None if self.source == "scale_categories" else self.manifest_id,
            **({"source": self.source} if self.source == "raw_record" else {}),
            **(
                {"manifest_ids": sorted({key[0] for key in scales()})}
                if self.source == "scale_categories"
                else {}
            ),
            "time_basis": self.time_axis,
            "time_axis": self.time_axis,
            "columns": [column.describe() for column in self.columns],
            **(
                {
                    "source_attribution_join": {
                        "table": _table_prefix(SLEEP) + "_intervals",
                        "column": "sleep_id",
                        "meaning": "Join on sleep_id for the watch associated with the parent session. The stage row has its own recorded source.",
                    }
                }
                if self.manifest_id == SLEEP_STAGE and self.source == "interval"
                else {}
            ),
        }


CYCLE_DATES = (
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
CYCLE_LENGTHS = ("period", "cycle", "avg_cycle_days", "avg_period_days", "latest_shift_days")

_DOCUMENT_TABLES: dict[str, tuple[str, str, tuple[SqlColumn, ...]]] = {
    "com.samsung.shealth.exercise.hr_zone.settings": (
        "exercise_hr_zone_settings",
        "instant",
        (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("time_ms", "INTEGER", "start_time", "ms_since_epoch"),
            SqlColumn("day", "TEXT"),
            SqlColumn(
                "activity_type",
                "TEXT",
                "exercise_id",
                meaning="Samsung activity type code as a decimal string; NULL for other values",
            ),
            SqlColumn("version", "INTEGER", "version", meaning="Samsung settings version"),
            SqlColumn(
                "zone_type",
                "INTEGER",
                "zone_type",
                enum={0: "max_hr_custom", 1: "max_hr_auto", 2: "at/ant", 3: "hrr"},
                meaning=(
                    "Zone scheme mode, codes from Samsung schema revision 0 version 1; "
                    "recorded zone boundaries are not included"
                ),
            ),
        ),
    ),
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
                for field in CYCLE_DATES
            ),
            *(SqlColumn(field, "INTEGER", field, unit="day") for field in CYCLE_LENGTHS),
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
    "exercise_heart_rate_thresholds": {"type", "is_valid"},
    "exercise_hr_zone_settings": {"version", "zone_type"},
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


def _category_columns(manifest: str, field: str, column_name: str) -> tuple[SqlColumn, ...]:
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
        *extra,
    )


def _add_document_and_interval_datasets(
    result: dict[str, SqlDataset], mid: str, prefix: str
) -> None:
    if mid == EXERCISE:
        name = "exercise_heart_rate_thresholds"
        columns = (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("time_ms", "INTEGER", "start_time", "ms_since_epoch"),
            SqlColumn("day", "TEXT"),
            SqlColumn("workout_id", "TEXT", meaning="Join to exercise_points.workout_id"),
            *(
                SqlColumn(
                    key,
                    "INTEGER",
                    f"sensing_status.heart_rate.{key}",
                    unit,
                    enum=HEART_RATE_THRESHOLD_MODES if key == "type" else None,
                    meaning=meaning,
                )
                for key, (unit, meaning) in HEART_RATE_THRESHOLDS.items()
            ),
        )
        result[name] = SqlDataset(mid, name, columns, "instant", "document")
    if mid in _DOCUMENT_TABLES:
        name, axis, columns = _DOCUMENT_TABLES[mid]
        result[name] = SqlDataset(mid, name, columns, axis, "document")
    _add_relative_datasets(result, mid)
    _add_interval_dataset(result, mid, prefix)


def _add_relative_datasets(result: dict[str, SqlDataset], mid: str) -> None:
    for (manifest, name), spec in RELATIVE_TABLES.items():
        if manifest != mid:
            continue
        cols = (
            (SqlColumn("record_id", "TEXT"), SqlColumn("day", "TEXT", "day_time"))
            if spec.anchor_source == "day_time"
            else (
                SqlColumn("record_id", "TEXT"),
                SqlColumn(spec.anchor_label, "INTEGER", spec.anchor_source, "ms_since_epoch"),
                SqlColumn("day", "TEXT"),
            )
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
        result[name] = SqlDataset(
            mid,
            name,
            cols,
            "utc_midnight_date" if spec.anchor_source == "day_time" else "relative",
            "relative",
        )


def _add_interval_dataset(result: dict[str, SqlDataset], mid: str, prefix: str) -> None:
    if mid in (SLEEP, SLEEP_STAGE, ALERTED_STRESS, ALERTED_HEART_RATE):
        name = prefix + "_intervals"
        cols = (
            SqlColumn("record_id", "TEXT"),
            SqlColumn("time_ms", "INTEGER", "start_time", "ms_since_epoch"),
            SqlColumn("end_time_ms", "INTEGER", "end_time", "ms_since_epoch"),
            SqlColumn("duration_ms", "INTEGER", unit="ms"),
            SqlColumn("day", "TEXT"),
        )
        if mid not in (ALERTED_STRESS, ALERTED_HEART_RATE):
            cols += (SqlColumn("sleep_id", "TEXT"),)
        if mid == ALERTED_HEART_RATE:
            cols += tuple(
                SqlColumn(field, "REAL", field, "bpm")
                for field in ("threshold", "heart_rate", "min", "max")
            )
            cols += (
                SqlColumn("alert_type", "INTEGER", "tag_id", enum=scales()[(mid, "tag_id")].labels),
                *_category_columns(mid, "tag_id", "alert_type"),
            )
        if mid == SLEEP_STAGE:
            cols += (
                SqlColumn("stage", "INTEGER", "stage", enum=_required_semantic_enum(mid, "stage")),
                *_category_columns(mid, "stage", "stage"),
            )
        result[name] = SqlDataset(mid, name, cols, "instant", "interval")


def _add_scalar_dataset(
    result: dict[str, SqlDataset], schemas: Registry, mid: str, prefix: str
) -> None:
    scalar_schema = _scalar_schema(schemas, mid)
    fields = _scalar_columns(schemas, mid, scalar_schema)
    if fields and mid != "com.samsung.shealth.exercise.route":
        basis = cast(MetricForm, metric_form(mid, fields[0].name)).time_basis
        axis = "day" if basis != "instant" else "instant"
        cols = (
            SqlColumn("record_id", "TEXT"),
            SqlColumn(
                "day" if axis == "day" else "time_ms",
                "TEXT" if axis == "day" else "INTEGER",
                source_path=SCALAR_TIME_FIELDS.get(mid) if axis == "instant" else None,
                unit=None if axis == "day" else "ms_since_epoch",
            ),
            *tuple(sorted(fields, key=lambda col: col.name)),
        )
        if axis == "instant":
            cols = (*cols[:2], SqlColumn("day", "TEXT"), *cols[2:])
        name = prefix + "_scalars"
        result[name] = SqlDataset(mid, name, cols, basis)


def _scalar_schema(schemas: Registry, mid: str) -> dict[str, RegistryField]:
    scalar_schema: dict[str, RegistryField] = {}
    for item in schemas.get(mid, {}).get("fields", []):
        path = item.get("path")
        if not isinstance(path, list):
            continue
        path_items = cast(list[object], path)
        if len(path_items) != 1 or not isinstance(path_items[0], str):
            continue
        scalar_schema[path_items[0]] = item
    _add_missing_scalar_fields(scalar_schema, mid)
    for manifest, field in scales():
        if manifest == mid and "." not in field:
            scalar_schema.setdefault(field, {})
    return scalar_schema


def _add_missing_scalar_fields(scalar_schema: dict[str, RegistryField], mid: str) -> None:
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


def _scalar_columns(
    schemas: Registry, mid: str, scalar_schema: dict[str, RegistryField]
) -> list[SqlColumn]:
    fields: list[SqlColumn] = []
    for field, item in scalar_schema.items():
        fields.extend(_scalar_field_columns(schemas, mid, field, item))
    return fields


def _semantic_enum(mid: str, field: str) -> dict[int, str] | None:
    semantic = SEMANTICS.get((mid, field))
    return semantic.get("enum") if semantic is not None else None


def _required_semantic_enum(mid: str, field: str) -> dict[int, str]:
    semantic = SEMANTICS[(mid, field)]
    if "enum" not in semantic:
        raise KeyError("enum")
    return semantic["enum"]


def _semantic_meaning(mid: str, field: str) -> str | None:
    semantic = SEMANTICS.get((mid, field))
    return semantic.get("meaning") if semantic is not None else None


def _scalar_field_columns(
    schemas: Registry, mid: str, field: str, item: RegistryField
) -> tuple[SqlColumn, ...]:
    kind = str(item.get("type", "")).lower()
    if (mid, field) in {
        ("com.samsung.health.food_info", "metric_serving_unit"),
        ("com.samsung.health.food_intake", "unit"),
    }:
        return (SqlColumn(field, "TEXT", field, meaning=SEMANTICS[mid, field]["meaning"]),)
    if (mid, field, kind) == (FITNESS_MISSION, "week", "text"):
        return (SqlColumn("week", "TEXT", "week", meaning="Week label supplied by Samsung"),)
    if mid == SLEEP_STAGE and field == "stage":
        return ()
    categorical = _scalar_category(mid, field)
    if not _include_scalar(schemas, mid, field, kind, categorical):
        return ()
    unit = metric_unit(mid, field, item)
    return (
        *_category_columns(mid, field, field),
        SqlColumn(
            field,
            "INTEGER" if kind in _INTEGER or categorical else "REAL",
            field,
            unit,
            _semantic_enum(mid, field),
            _scalar_meaning(mid, field),
            unit_status=metric_unit_status(mid, field, unit),
        ),
    )


def _scalar_meaning(mid: str, field: str) -> str | None:
    return (
        _semantic_meaning(mid, field)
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
        else None
    )


def _scalar_category(mid: str, field: str) -> bool:
    scale = scales().get((mid, field))
    semantic = SEMANTICS.get((mid, field))
    return isinstance(scale, CategoryScale) or (semantic is not None and "enum" in semantic)


def _include_scalar(schemas: Registry, mid: str, field: str, kind: str, categorical: bool) -> bool:
    if kind not in _NUMERIC and not categorical and scales().get((mid, field)) is None:
        return False
    return (
        field_selection_policy(mid, field, schemas) != "invalid"
        or (mid, field) in _SQL_ONLY_FIELDS
        or (mid, field) in CATEGORY_SCALES
    )


def _add_form_datasets(
    result: dict[str, SqlDataset], schemas: Registry, mid: str, prefix: str
) -> None:
    groups: dict[FormKey, list[MetricForm]] = {}
    for (name, _), form in sorted(FORMS.items()):
        if name == mid:
            key = (form.source, form.shape, form.collection_path, form.time_field)
            groups.setdefault(key, []).append(form)
    if mid == MOVEMENT:
        form = DESCRIBED_FORMS[(mid, "binning_data.activity_level")]
        groups[(form.source, form.shape, form.collection_path, form.time_field)] = [form]
    for key, forms in groups.items():
        name = _form_dataset_name(mid, prefix, key)
        result[name] = _form_dataset(schemas, mid, name, key, forms)


def _form_dataset_name(mid: str, prefix: str, key: FormKey) -> str:
    source, shape, collection, time_field = key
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
    return name


def _form_dataset(
    schemas: Registry, mid: str, name: str, key: FormKey, forms: list[MetricForm]
) -> SqlDataset:
    source, shape, _, _ = key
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
    cols.extend(_form_columns(schemas, mid, shape, forms))
    if shape != "summary":
        for form in forms:
            cols.extend(_category_columns(mid, form.field, form.value_key))
    return SqlDataset(mid, name, tuple(cols), "instant", source, tuple(forms))


def _form_columns(
    schemas: Registry, mid: str, shape: str, forms: list[MetricForm]
) -> list[SqlColumn]:
    cols: list[SqlColumn] = []
    for form in forms:
        column_name = cast(str, form.selector) if shape == "summary" else form.value_key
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
                "INTEGER" if form.unit == "boolean" else "REAL",
                form.field,
                unit,
                meaning=_semantic_meaning(mid, form.field),
                unit_status=metric_unit_status(mid, form.field, unit),
            )
        )
    return cols


def _add_scale_categories(result: dict[str, SqlDataset], names: set[str]) -> None:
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


def _mark_non_measurement_columns(result: dict[str, SqlDataset]) -> None:
    for name, dataset in result.items():
        non_measurements = _NON_MEASUREMENT_COLUMNS.get(name, set())
        result[name] = replace(
            dataset,
            payload_columns=tuple(
                replace(column, unit_status="not_applicable")
                if column.name in non_measurements
                else column
                for column in dataset.payload_columns
            ),
        )


def _add_raw_datasets(result: dict[str, SqlDataset], schemas: Registry, names: set[str]) -> None:
    for mid in sorted(names):
        name = "raw_" + sha256(mid.encode("utf-8")).hexdigest()
        result[name] = SqlDataset(
            mid,
            name,
            (
                SqlColumn("record_id", "TEXT"),
                SqlColumn("start_time_ms", "INTEGER", "start_time", "ms_since_epoch"),
                SqlColumn("end_time_ms", "INTEGER", "end_time", "ms_since_epoch"),
                SqlColumn("data", "TEXT", meaning="Privacy-filtered record as JSON"),
            ),
            "indexed_range",
            "raw_record",
            binary_fields=frozenset(
                path[0]
                for field in schemas.get(mid, {}).get("fields", [])
                if str(field.get("type")).lower() in ("blob", "file")
                and len(path := cast(Sequence[str], field.get("path", []))) == 1
            ),
        )


def build_sql_datasets(
    schemas: Registry, names: set[str], *, manifest_id: str | None = None
) -> dict[str, SqlDataset]:
    if manifest_id is not None:
        names &= {manifest_id}
    result: dict[str, SqlDataset] = {}
    for mid in sorted(names):
        prefix = _table_prefix(mid)
        _add_document_and_interval_datasets(result, mid, prefix)
        _add_scalar_dataset(result, schemas, mid, prefix)
        _add_form_datasets(result, schemas, mid, prefix)
    _add_scale_categories(result, names)
    _mark_non_measurement_columns(result)
    _add_raw_datasets(result, schemas, names)
    return result

"""Metric registry access and shared field selection and unit rules."""

import json
import re
from pathlib import Path

from .metric_forms import CARDIO, DESCRIBED_FORMS, EXERCISE, FORMS, HEART_HEALTH_SCORE
from .samsung_field_dictionary import CATEGORY_SCALES, CategoryScale
from .semantics import ENERGY_SCORE, SEMANTICS


def load_registry(cache_path: Path) -> tuple[dict, str]:
    try:
        registry = json.loads((cache_path.parent / "metric-registry/registry.json").read_text())
        if registry.get("version") != 1 or not isinstance(registry.get("schemas"), dict):
            raise ValueError
        return registry["schemas"], "available"
    except (OSError, ValueError, TypeError, AttributeError):
        return {}, "unavailable"


def field_selection_policy(manifest_id: str, field: str, schemas: dict) -> str:
    if manifest_id == CARDIO and field in (
        "training_load",
        "recovery_time",
        "accumulated_training_load",
    ):
        return "observed"
    if (manifest_id, field) in {
        ("com.samsung.health.food_info", "metric_serving_amount"),
        ("com.samsung.health.food_intake", "amount"),
    }:
        return "invalid"
    if manifest_id == "com.samsung.health.user_profile" or not re.fullmatch(
        r"[a-z][a-z0-9_]{0,99}", field
    ):
        return "invalid"
    parts = set(field.split("_"))
    if (manifest_id, field) == (HEART_HEALTH_SCORE, "body_mass_index_score"):
        parts.remove("index")
    forbidden_parts = {
        "id",
        "uuid",
        "device",
        "hardware",
        "private",
        "secret",
        "token",
        "flag",
        "status",
        "version",
        "type",
        "tag",
        "index",
        "latitude",
        "longitude",
        "gps",
        "location",
        "source",
        "package",
        "pkg",
        "offset",
        "timestamp",
        "date",
        "start",
        "end",
        "create",
        "update",
        "note",
        "comment",
        "text",
        "description",
        "serial",
        "mac",
        "address",
        "user",
        "account",
        "system",
        "internal",
        "encrypted",
        "decrypt",
        "binning",
        "file",
        "url",
        "uri",
        "path",
        "raw",
    }
    if parts & forbidden_parts:
        return "invalid"
    semantic = SEMANTICS.get((manifest_id, field), {})
    declared = next(
        (
            item
            for item in schemas.get(manifest_id, {}).get("fields", [])
            if item.get("path") == [field]
        ),
        {},
    )
    numeric_type = str(declared.get("type", "")).lower() in {
        "float",
        "double",
        "integer",
        "int",
        "long",
        "short",
        "number",
    }
    unit = semantic.get("unit") or (numeric_type and declared.get("attributes", {}).get("unit"))
    if unit == "ms_since_epoch":
        return "invalid"
    if unit:
        return "declared"
    if (
        manifest_id == ENERGY_SCORE
        and numeric_type
        and field
        in {
            "activity_balance_short_term_activity",
            "activity_balance_long_term_activity",
            "active_time_scale",
            "mvpa_time_scale",
            "mvpa_impulse_scale",
            "activity_balance_scale",
        }
    ):
        return "observed"
    if (manifest_id, field) == (
        "com.samsung.shealth.tracker.floors_day_summary",
        "floor_count",
    ):
        return "observed"
    stream = manifest_id.removeprefix("com.samsung.health.")
    if (
        stream != manifest_id
        and re.fullmatch(r"[a-z]+_rate", stream)
        and not set(stream.split("_")) & forbidden_parts
        and field in {"average", "mean", "min", "max"}
        and numeric_type
    ):
        return "observed"
    metric_words = {
        "weight",
        "height",
        "fat",
        "mass",
        "muscle",
        "water",
        "duration",
        "efficiency",
        "score",
        "count",
        "step",
        "steps",
        "distance",
        "calorie",
        "calories",
        "energy",
        "heart",
        "pulse",
        "speed",
        "rate",
        "oxygen",
        "spo2",
        "glucose",
        "pressure",
        "temperature",
        "stress",
        "time",
        "bmi",
        "vfa",
        "vo2",
    }
    modifiers = {
        "body",
        "skeletal",
        "total",
        "sleep",
        "active",
        "dynamic",
        "mean",
        "min",
        "max",
        "average",
        "resting",
        "basal",
        "systolic",
        "diastolic",
        "blood",
        "deep",
        "rem",
        "light",
        "awake",
        "exercise",
        "daily",
        "floors",
        "skin",
        "level",
        "percentage",
        "free",
    }
    if not parts & metric_words or not parts <= metric_words | modifiers:
        return "invalid"
    return "observed"


def metric_unit(manifest_id: str, field: str, declared: dict | None = None) -> str | None:
    if (manifest_id, field) in {
        ("com.samsung.health.food_info", "metric_serving_amount"),
        ("com.samsung.health.food_intake", "amount"),
    }:
        return None
    form = FORMS.get((manifest_id, field)) or DESCRIBED_FORMS.get((manifest_id, field))
    if "enum" in SEMANTICS.get((manifest_id, field), {}) or isinstance(
        CATEGORY_SCALES.get((manifest_id, field)), CategoryScale
    ):
        return None
    if (manifest_id, field) == ("com.samsung.shealth.tracker.floors_day_summary", "floor_count"):
        return "count"
    return (
        SEMANTICS.get((manifest_id, field), {}).get("unit")
        or (form.unit if form else None)
        or (declared or {}).get("attributes", {}).get("unit")
    )


def unit_status(unit: str | None, *, categorical: bool = False) -> str:
    return "not_applicable" if categorical else "known" if unit is not None else "unknown"


def metric_unit_status(manifest_id: str, field: str, unit: str | None) -> str:
    form = FORMS.get((manifest_id, field))
    return unit_status(
        unit,
        categorical="enum" in SEMANTICS.get((manifest_id, field), {})
        or isinstance(CATEGORY_SCALES.get((manifest_id, field)), CategoryScale)
        or (manifest_id == EXERCISE and form is not None and form.shape == "summary"),
    )

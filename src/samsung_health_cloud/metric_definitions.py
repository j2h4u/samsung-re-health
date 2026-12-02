"""Metric registry access and shared field selection and unit rules."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict, TypeGuard, cast

from .metric_forms import CARDIO, DESCRIBED_FORMS, EXERCISE, FORMS, HEART_HEALTH_SCORE
from .samsung_field_dictionary import CATEGORY_SCALES, CategoryScale
from .semantics import ENERGY_SCORE, SEMANTICS


class RegistryDocumentation(TypedDict, total=False):
    text: str
    attributes: dict[str, str]


class RegistryField(TypedDict, total=False):
    path: list[str]
    type: str | None
    attributes: dict[str, str]
    constraints: list[dict[str, str]]
    descriptions: list[RegistryDocumentation]
    titles: list[RegistryDocumentation]
    formula: str | None


class RegistrySchema(TypedDict, total=False):
    fields: list[RegistryField]
    descriptions: list[RegistryDocumentation]
    titles: list[RegistryDocumentation]
    imports: list[dict[str, str]]
    provenance: str
    schema_revision: int
    manifest_version: int
    parent: str | None


Registry = dict[str, RegistrySchema]


def _string_map(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str)
        for key, item in cast("dict[object, object]", value).items()
    )


def _documents(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for document in cast("list[object]", value):
        if not isinstance(document, dict):
            return False
        item = cast("dict[object, object]", document)
        if "text" in item and not isinstance(item["text"], str):
            return False
        if "attributes" in item and not _string_map(item["attributes"]):
            return False
    return True


def _field_valid(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    item = cast("dict[object, object]", value)
    return _valid_optional(
        item,
        {
            "path": _string_list,
            "type": _optional_string,
            "formula": _optional_string,
            "attributes": _string_map,
            "constraints": _string_maps,
            "titles": _documents,
            "descriptions": _documents,
        },
    )


def _schema_valid(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    item = cast("dict[object, object]", value)
    return _valid_optional(
        item,
        {
            "fields": _fields,
            "schema_revision": _integer,
            "manifest_version": _integer,
            "parent": _optional_string,
            "provenance": _string,
            "imports": _string_maps,
            "titles": _documents,
            "descriptions": _documents,
        },
    )


def _valid_optional(
    item: dict[object, object], checks: dict[str, Callable[[object], bool]]
) -> bool:
    return all(key not in item or check(item[key]) for key, check in checks.items())


def _optional_string(value: object) -> bool:
    return value is None or isinstance(value, str)


def _string(value: object) -> bool:
    return isinstance(value, str)


def _integer(value: object) -> bool:
    return type(value) is int


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in cast("list[object]", value))


def _string_maps(value: object) -> bool:
    return isinstance(value, list) and all(_string_map(x) for x in cast("list[object]", value))


def _fields(value: object) -> bool:
    return isinstance(value, list) and all(_field_valid(x) for x in cast("list[object]", value))


def _is_registry(value: object) -> TypeGuard[Registry]:
    return isinstance(value, dict) and all(
        isinstance(key, str) and _schema_valid(schema)
        for key, schema in cast("dict[object, object]", value).items()
    )


def load_registry(cache_path: Path) -> tuple[Registry, str]:
    try:
        registry = cast(
            "object", json.loads((cache_path.parent / "metric-registry/registry.json").read_text())
        )
        if not isinstance(registry, dict):
            raise ValueError
        registry = cast("dict[object, object]", registry)
        schemas = registry.get("schemas")
        if registry.get("version") != 1 or not _is_registry(schemas):
            raise ValueError
        return schemas, "available"
    except (OSError, ValueError, TypeError, AttributeError):
        return {}, "unavailable"


def field_selection_policy(manifest_id: str, field: str, schemas: Registry) -> str:
    if manifest_id == CARDIO and field in (
        "training_load",
        "recovery_time",
        "accumulated_training_load",
    ):
        return "observed"
    if (
        (manifest_id, field)
        in {
            ("com.samsung.health.food_info", "metric_serving_amount"),
            ("com.samsung.health.food_intake", "amount"),
        }
        or manifest_id == "com.samsung.health.user_profile"
        or not re.fullmatch(r"[a-z][a-z0-9_]{0,99}", field)
    ):
        return "invalid"
    parts, forbidden_parts = _field_parts(manifest_id, field)
    if parts & forbidden_parts:
        return "invalid"
    unit, numeric_type = _declared_unit(manifest_id, field, schemas)
    if unit == "ms_since_epoch":
        return "invalid"
    if unit:
        return "declared"
    return (
        "observed"
        if _is_observed_field(manifest_id, field, parts, forbidden_parts, numeric_type=numeric_type)
        else "invalid"
    )


def _declared_unit(
    manifest_id: str, field: str, schemas: Registry
) -> tuple[str | bool | None, bool]:
    semantic = SEMANTICS.get((manifest_id, field))
    declared: RegistryField = next(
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
    unit = (semantic.get("unit") if semantic else None) or (
        numeric_type and declared.get("attributes", {}).get("unit")
    )
    return unit, numeric_type


def _field_parts(manifest_id: str, field: str) -> tuple[set[str], set[str]]:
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
    return parts, forbidden_parts


def _is_observed_field(
    manifest_id: str, field: str, parts: set[str], forbidden_parts: set[str], *, numeric_type: bool
) -> bool:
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
        return True
    if (manifest_id, field) == (
        "com.samsung.shealth.tracker.floors_day_summary",
        "floor_count",
    ):
        return True
    stream = manifest_id.removeprefix("com.samsung.health.")
    if (
        stream != manifest_id
        and re.fullmatch(r"[a-z]+_rate", stream)
        and not set(stream.split("_")) & forbidden_parts
        and field in {"average", "mean", "min", "max"}
        and numeric_type
    ):
        return True
    return _has_metric_words(parts)


def _has_metric_words(parts: set[str]) -> bool:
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
    return bool(parts & metric_words) and parts <= metric_words | modifiers


def metric_unit(manifest_id: str, field: str, declared: RegistryField | None = None) -> str | None:
    if (manifest_id, field) in {
        ("com.samsung.health.food_info", "metric_serving_amount"),
        ("com.samsung.health.food_intake", "amount"),
    }:
        return None
    form = FORMS.get((manifest_id, field)) or DESCRIBED_FORMS.get((manifest_id, field))
    semantic = SEMANTICS.get((manifest_id, field))
    if _categorical(manifest_id, field):
        return None
    if (manifest_id, field) == ("com.samsung.shealth.tracker.floors_day_summary", "floor_count"):
        return "count"
    return (
        (semantic.get("unit") if semantic else None)
        or (form.unit if form else None)
        or (declared or {}).get("attributes", {}).get("unit")
    )


def unit_status(unit: str | None, *, categorical: bool = False) -> str:
    return "not_applicable" if categorical else "known" if unit is not None else "unknown"


def metric_unit_status(manifest_id: str, field: str, unit: str | None) -> str:
    form = FORMS.get((manifest_id, field))
    return unit_status(
        unit,
        categorical=_categorical(manifest_id, field)
        or (manifest_id == EXERCISE and form is not None and form.shape == "summary"),
    )


def _categorical(manifest_id: str, field: str) -> bool:
    semantic = SEMANTICS.get((manifest_id, field))
    return (semantic is not None and "enum" in semantic) or isinstance(
        CATEGORY_SCALES.get((manifest_id, field)), CategoryScale
    )

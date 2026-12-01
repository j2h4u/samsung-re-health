"""Offline discovery of Samsung's published metric schemas."""

import json
import re
from pathlib import Path

from .exceptions import SamsungHealthCloudError, UsageError
from .metric_forms import (
    CARDIO_DAILY,
    DESCRIBED_FORMS,
    EXERCISE,
    FITNESS_INDEX,
    FITNESS_MISSION,
    FORMS,
    HEART_HEALTH_SCORE,
    SLEEP_COACHING_MISSION,
    SLEEP_COACHING_SESSION,
    VITALS,
    metric_form,
)
from .samsung_field_dictionary import (
    CATEGORY_SCALES,
    MYOTEST_OVERALL,
    MYOTEST_SCORE,
    CategoryScale,
    myotest_field,
    myotest_field_path,
    myotest_value_fields,
)
from .scale_catalog import scales
from .semantics import ENERGY_SCORE, ENERGY_SCORE_COMPONENTS, SCALAR_MISSING_VALUES, SEMANTICS
from .serialization import is_visible_record_field

GROUPS = {
    "Activity": [
        CARDIO_DAILY,
        "com.samsung.health.exercise",
        "com.samsung.health.floors_climbed",
        "com.samsung.health.step_count",
        "com.samsung.shealth.step_daily_trend",
        "com.samsung.shealth.activity.day_summary",
        "com.samsung.shealth.active_calories.goal",
    ],
    "Food intake": [
        "com.samsung.health.nutrition",
        "com.samsung.health.water_intake",
        "com.samsung.health.caffeine_intake",
    ],
    "Rest": [
        "com.samsung.health.sleep",
        "com.samsung.health.sleep_stage",
        "com.samsung.shealth.sleep_goal",
        SLEEP_COACHING_SESSION,
        SLEEP_COACHING_MISSION,
        VITALS,
    ],
    "Healthcare": [
        "com.samsung.health.weight",
        "com.samsung.health.height",
        "com.samsung.health.heart_rate",
        "com.samsung.health.blood_glucose",
        "com.samsung.health.blood_pressure",
        "com.samsung.health.body_temperature",
        "com.samsung.health.oxygen_saturation",
        "com.samsung.health.skin_temperature",
    ],
    "Score": [
        "com.samsung.shealth.vitality_score",
        FITNESS_INDEX,
        FITNESS_MISSION,
        HEART_HEALTH_SCORE,
    ],
    "User profile": ["com.samsung.health.user_profile"],
}
GROUP_SOURCE = "https://developer.samsung.com/health/data/migration-guide/overview.html"
BODY_FAT_SOURCE = "https://developer.samsung.com/health/data/api-reference/-shd/com.samsung.android.sdk.health.data.request/-data-type/-body-composition-type/index.html"
ENERGY_SOURCE = "https://developer.samsung.com/health/data/api-reference/-shd/com.samsung.android.sdk.health.data.request/-data-type/-energy-score-type/index.html"


def normalize(value: str) -> str:
    return re.sub(r"[\W_]+", " ", value.casefold()).strip()


def load_registry(cache_path: Path) -> tuple[dict, str]:
    try:
        registry = json.loads((cache_path.parent / "metric-registry/registry.json").read_text())
        if registry.get("version") != 1 or not isinstance(registry.get("schemas"), dict):
            raise ValueError
        return registry["schemas"], "available"
    except (OSError, ValueError, TypeError, AttributeError):
        return {}, "unavailable"


def field_selection_policy(manifest_id: str, field: str, schemas: dict) -> str:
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


def group_for(name: str) -> str:
    return next((group for group, ids in GROUPS.items() if name in ids), "Ungrouped")


def overview(schemas: dict, status: str, local: set[str]) -> dict:
    groups = []
    for group in [*GROUPS, "Ungrouped"]:
        names = sorted(name for name in schemas if group_for(name) == group)
        candidates = {
            "Activity": ("com.samsung.health.exercise", "distance"),
            "Food intake": ("com.samsung.health.nutrition", "calorie"),
            "Rest": ("com.samsung.health.sleep_stage", "stage"),
            "Healthcare": ("com.samsung.health.weight", "body_fat"),
            "Score": (ENERGY_SCORE, "total_score"),
        }
        examples = []
        candidate = candidates.get(group)
        if (
            candidate
            and candidate[0] in schemas
            and any(
                item.get("path") == [candidate[1]]
                for item in schemas[candidate[0]].get("fields", [])
            )
        ):
            name, field = candidate
            examples.append(
                {"manifest_id": name, "field": field, "stream_has_local_records": name in local}
            )
        groups.append(
            {
                "name": group,
                "types": len(names),
                "local_types": sum(n in local for n in names),
                "examples": examples,
            }
        )
    return {"registry": status, "group_source": GROUP_SOURCE, "groups": groups}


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


def search(schemas: dict, status: str, query: str, limit: int, offset: int, local=None) -> dict:
    needle = normalize(query)
    if not needle:
        raise UsageError("query cannot be blank")
    matches = []
    for name, schema in schemas.items():
        for item in schema.get("fields", []):
            path = ".".join(item.get("path", []))
            if myotest_field(name, path):
                continue
            descriptions = item.get("descriptions", [])
            titles = item.get("titles", [])
            texts = [name, path, *[d.get("text", "") for d in descriptions + titles]]
            semantic = SEMANTICS.get((name, path), {})
            if semantic and name in (VITALS, ENERGY_SCORE):
                texts.append(semantic.get("meaning", ""))
            component = ENERGY_SCORE_COMPONENTS.get(path) if name == ENERGY_SCORE else None
            if name == ENERGY_SCORE and path == "total_score":
                texts.append("Energy Score")
            if component:
                texts.append(f"Energy Score component: {component}")
            if name == FITNESS_INDEX and (name, path) in SEMANTICS:
                texts.append("Fitness Index")
            if name == FITNESS_MISSION and ((name, path) in SEMANTICS or path == "week"):
                texts.append("Fitness Index weekly mission")
            if name == SLEEP_COACHING_SESSION and path in (
                "type",
                "start_date",
                "end_date",
                "mission_count",
                "goal",
                "latest_level",
            ):
                texts.append("Sleep Coaching session")
            if name == SLEEP_COACHING_MISSION and path in (
                "mission_id",
                "is_done",
                "answer",
                "day_index",
            ):
                texts.append("Sleep Coaching mission")
            if name == HEART_HEALTH_SCORE and (name, path) in SEMANTICS:
                texts.append("Heart Health Score")
            if name == CARDIO_DAILY and path in ("accumulated_training_load", "recovery_time"):
                texts.append(
                    "Daily Cardio Load"
                    if path == "accumulated_training_load"
                    else "Daily Cardio Load recovery time"
                )
            normalized = [normalize(t) for t in texts]
            if any(needle in t for t in normalized):
                matches.append(
                    (
                        0 if needle in normalized else 1,
                        name,
                        path,
                        {
                            "manifest_id": name,
                            "field": path,
                            "description": descriptions[0].get("text") if descriptions else None,
                            "unit": metric_unit(name, path, item),
                            **({"display_name": f"Energy Score: {component}"} if component else {}),
                        },
                    )
                )
    for (name, path), form in {**DESCRIBED_FORMS, **FORMS}.items():
        if (name not in schemas and name not in (local or set())) or any(
            ".".join(item.get("path", [])) == path
            for item in schemas.get(name, {}).get("fields", [])
        ):
            continue
        if needle in normalize(name) or needle in normalize(path):
            matches.append(
                (
                    0 if needle in (normalize(name), normalize(path)) else 1,
                    name,
                    path,
                    {
                        "manifest_id": name,
                        "field": path,
                        "description": None,
                        "unit": form.unit,
                        "measurement_form": form.shape,
                        "provenance": "observed_local_payload",
                    },
                )
            )
    for data_type, definition in myotest_value_fields().items():
        path = myotest_field_path(data_type)
        texts = [EXERCISE, path, definition.title, definition.description]
        for item in schemas.get(EXERCISE, {}).get("fields", []):
            if ".".join(item.get("path", [])) == path:
                texts.extend(
                    d.get("text", "") for d in item.get("descriptions", []) + item.get("titles", [])
                )
        normalized = [normalize(text) for text in texts]
        if any(needle in text for text in normalized):
            matches.append(
                (
                    0 if needle in normalized else 1,
                    EXERCISE,
                    path,
                    {
                        "manifest_id": EXERCISE,
                        "field": path,
                        "display_name": definition.title,
                        "description": definition.description,
                        "unit": definition.unit,
                    },
                )
            )
    matches.sort(key=lambda row: row[:3])
    return {
        "query": query,
        "matches": [row[3] for row in matches[offset : offset + limit]],
        "total": len(matches),
        "offset": offset,
        "limit": limit,
        "registry": status,
    }


def form_metadata(form) -> dict:
    return {
        key: value
        for key in ("collection_path", "time_field", "unit")
        if (value := getattr(form, key)) is not None
    }


def myotest_form(field: str, definition) -> dict:
    return {
        "field": field,
        "shape": "points",
        "source": "additional_internal",
        "time_basis": "relative",
        "time_field": "duration",
        "grouping_time_basis": "workout start in the configured timezone",
        "unit": definition.unit,
        "unit_status": "known",
        "category_scales": {
            "points": CATEGORY_SCALES[EXERCISE, MYOTEST_SCORE].describe(),
            "workouts": CATEGORY_SCALES[EXERCISE, MYOTEST_OVERALL].describe(),
        },
    }


def measurement_forms(
    manifest_id: str, allow_records: bool, schemas: dict | None = None
) -> list[dict]:
    forms = [
        {
            "field": path,
            "shape": form.shape,
            "source": form.source,
            "time_basis": form.time_basis,
            "provenance": "observed_local_payload",
            "grouped_analysis_supported": (manifest_id, path) in FORMS and allow_records,
            **form_metadata(form),
        }
        for (name, path), form in sorted({**DESCRIBED_FORMS, **FORMS}.items())
        if name == manifest_id
    ]
    for form in forms:
        path = form["field"]
        declared = next(
            (
                item
                for item in (schemas or {}).get(manifest_id, {}).get("fields", [])
                if item.get("path") == path.split(".")
            ),
            None,
        )
        unit = metric_unit(manifest_id, path, declared)
        if unit is not None:
            form["unit"] = unit
        if (manifest_id, path) in FORMS:
            form["unit_status"] = metric_unit_status(manifest_id, path, unit)
        if scale := CATEGORY_SCALES.get((manifest_id, form["field"])):
            form["category_scales"] = {"points": scale.describe()}
    if manifest_id == EXERCISE:
        forms.extend(
            {
                **myotest_form(myotest_field_path(data_type), definition),
                "display_name": definition.title,
                "source_versions": list(definition.source_versions),
                "grouped_analysis_supported": allow_records,
            }
            for data_type, definition in sorted(myotest_value_fields().items())
        )
    return forms


def field_detail(
    schemas: dict,
    manifest_id: str,
    field: str,
    present: bool,
    local_stream: bool,
    allow_records: bool,
    active: bool,
    selectable: bool,
) -> dict:
    schema = schemas.get(manifest_id, {})
    match = next(
        (f for f in schema.get("fields", []) if ".".join(f.get("path", [])) == field), None
    )
    form = metric_form(manifest_id, field)
    nested_form = (
        form if (manifest_id, field) in FORMS else DESCRIBED_FORMS.get((manifest_id, field))
    )
    definition = myotest_field(manifest_id, field)
    scale = scales().get((manifest_id, field))
    overall = manifest_id == EXERCISE and nested_form is not None and nested_form.shape == "summary"
    if overall:
        scale = CATEGORY_SCALES[EXERCISE, MYOTEST_OVERALL]
    if match is None:
        if not selectable and nested_form is None and definition is None and scale is None:
            raise UsageError("field not found in registry")
        match = {"path": [field]}
    pilot = manifest_id == "com.samsung.health.weight" and field == "body_fat"
    readable = selectable or ("." not in field and is_visible_record_field(field))
    reason = (
        "Select this field in read_records"
        if present and selectable and active and allow_records
        else "Available in unprojected redacted records"
        if present and readable and active and allow_records
        else "Record access is disabled"
        if not allow_records
        else "Manifest is not in the active local catalog"
        if not active
        else "No local record contains a usable value"
        if not present
        else "Field is redacted by the record privacy policy"
    )
    result = {
        "manifest_id": manifest_id,
        "field": field,
        "schema_revision": schema.get("schema_revision"),
        "manifest_version": schema.get("manifest_version"),
        "provenance": schema.get("provenance"),
        "description": match.get("descriptions", []),
        "type": match.get("type"),
        "unit": metric_unit(manifest_id, field, match),
        "formula": match.get("formula"),
        "local": {
            "available": present,
            "reason": "Usable value found in local records"
            if present
            else "No local record contains a usable value"
            if local_stream
            else "No local records for this manifest",
        },
        "read_records": {
            "available": bool(present and readable and active and allow_records),
            "reason": reason,
        },
        "field_selection": selectable and active and allow_records,
        "display_name": "Energy Score"
        if manifest_id == ENERGY_SCORE and field == "total_score"
        else None,
    }
    projections = [
        path for (name, path), item in FORMS.items() if name == manifest_id and item.source == field
    ]
    if projections:
        result["measurement_projections"] = projections
    if nested_form:
        result["measurement_form"] = {
            "shape": nested_form.shape,
            "source": nested_form.source,
            "field": field,
            "time_basis": nested_form.time_basis,
            "provenance": "observed_local_payload",
            **form_metadata(nested_form),
        }
    elif selectable:
        result["measurement_form"] = {
            "shape": "scalar",
            "source": field,
            "field": field,
            "time_basis": form.time_basis,
        }
        result["measurement_form"]["time_field"] = (
            (form.time_field or "start_time") if form.time_basis == "instant" else "day_time"
        )
    if nested_form or selectable:
        result["grouped_analysis_supported"] = bool(
            (selectable or (manifest_id, field) in FORMS) and active and allow_records
        )
    semantic = SEMANTICS.get((manifest_id, field), {})
    if "." in field:
        result["local"] = {
            "available": None,
            "reason": "Nested field presence has not been checked",
        }
        result["read_records"] = {
            "available": None,
            "reason": "Nested field visibility has not been checked",
        }
    if semantic:
        result["documented_semantics"] = semantic
        result["unit"] = semantic.get("unit") or result["unit"]
    if nested_form:
        result["unit"] = result["unit"] or nested_form.unit
        if result["unit"] is not None:
            result["measurement_form"]["unit"] = result["unit"]
    if scale:
        scope = "workouts" if overall else "points" if nested_form else "records"
        result["category_scales"] = {scope: scale.describe()}
        if (manifest_id, field) in CATEGORY_SCALES or overall:
            result["grouped_analysis_supported"] = bool(active and allow_records)
    if overall and allow_records and active:
        result["sql"] = {
            "table": "running_dynamics_ratings",
            "column": "overall_score",
            "filter": {"column": "data_type", "value": nested_form.selector},
            "category_column": "overall_category",
            "status_column": "overall_status",
            "scale_id_column": "overall_score_scale_id",
            "category_code_column": "overall_score_category_code",
            "category_table": "metric_scale_categories",
        }
    if definition:
        data_type = next(
            data_type
            for data_type in myotest_value_fields()
            if myotest_field_path(data_type) == field
        )
        result["display_name"] = definition.title
        result["description"] = [{"text": definition.description}]
        result["unit"] = definition.unit
        result["source_versions"] = list(definition.source_versions)
        result["measurement_form"] = myotest_form(field, definition)
        result["category_scales"] = result["measurement_form"]["category_scales"]
        result["grouped_analysis_supported"] = bool(active and allow_records)
        if allow_records and active:
            result["sql"] = {
                "table": "running_dynamics_points",
                "column": "normalized_value",
                "filter": {"column": "data_type", "value": data_type},
                "raw_column": "value",
                "unit_column": "value_unit",
                "category_column": "score_category",
                "scale_id_column": "score_scale_id",
                "category_code_column": "score_category_code",
                "category_table": "metric_scale_categories",
                "workout_rating_table": "running_dynamics_ratings",
                "workout_rating_scale_id_column": "overall_score_scale_id",
                "workout_rating_category_code_column": "overall_score_category_code",
            }
    if pilot:
        result["formula"] = {
            "expression": "body fat mass / total body mass * 100",
            "source": BODY_FAT_SOURCE,
            "note": "This defines the percentage; Samsung's sensor estimation algorithm is not documented here.",
        }
    if manifest_id == ENERGY_SCORE and field in ENERGY_SCORE_COMPONENTS:
        result["display_name"] = f"Energy Score: {ENERGY_SCORE_COMPONENTS[field]}"
    if manifest_id == ENERGY_SCORE and field == "total_score":
        result["energy_score"] = {
            "components": ["sleep", "activity", "heart rate"],
            "component_fields": dict(ENERGY_SCORE_COMPONENTS),
            "formula": "Samsung does not document the full formula",
            "source": ENERGY_SOURCE,
        }
    if definition or (manifest_id, field) in FORMS or selectable or "enum" in semantic or scale:
        result["unit_status"] = unit_status(
            result["unit"], categorical="enum" in semantic or isinstance(scale, CategoryScale)
        )
    return result


def discover(
    cache,
    cache_path: Path,
    allow_records: bool,
    *,
    group=None,
    query=None,
    manifest_id=None,
    field=None,
    limit=50,
    offset=0,
):
    schemas, status = load_registry(cache_path)
    if any(value is not None and not value.strip() for value in (group, query, field)):
        raise UsageError("discovery parameters cannot be blank")
    if field and not manifest_id:
        raise UsageError("field requires manifest_id")
    if sum(x is not None for x in (group, query, field)) > 1 or (
        manifest_id and (group is not None or query is not None)
    ):
        raise UsageError("choose one discovery mode")
    if any(len(x) > 255 for x in (group, query, field) if x):
        raise UsageError("discovery parameter is too long")
    if query is not None:
        try:
            local = {item.manifest_id for item in cache.load()}
        except SamsungHealthCloudError:
            local = set()
        return search(schemas, status, query, limit, offset, local)
    if group:
        selected = next(
            (name for name in [*GROUPS, "Ungrouped"] if normalize(name) == normalize(group)), None
        )
        if selected is None:
            raise UsageError("unknown metric group")
        return {
            "group": selected,
            "types": sorted(name for name in schemas if group_for(name) == selected),
            "registry": status,
        }
    if field:
        policy = field_selection_policy(manifest_id, field, schemas)
        missing_value = SCALAR_MISSING_VALUES.get((manifest_id, field))
        numeric_present = policy != "invalid" and cache.has_field_value(
            manifest_id, field, numeric=True, missing_value=missing_value
        )
        selectable = policy == "declared" or (policy == "observed" and numeric_present)
        present = (
            numeric_present
            if selectable
            else (
                False
                if (manifest_id, field) in FORMS
                else cache.has_field_value(manifest_id, field)
            )
        )
        active = manifest_id in {item.manifest_id for item in cache.load()}
        detail = field_detail(
            schemas,
            manifest_id,
            field,
            present,
            cache.total_records(manifest_id) > 0,
            allow_records,
            active,
            selectable,
        )
        if active and allow_records and (manifest_id, field) in scales():
            from .sql_datasets import sql_datasets

            for dataset in sql_datasets(cache, cache_path, manifest_id=manifest_id).values():
                for column in dataset.columns:
                    if column.source_path == field and column.category_part == "scale_id":
                        prefix = column.name.removesuffix("_scale_id")
                        detail["sql"] = {
                            "table": dataset.name,
                            "column": prefix,
                            "category_column": prefix + "_category",
                            "status_column": prefix + "_status",
                            "scale_id_column": column.name,
                            "category_code_column": prefix + "_category_code",
                            "category_table": "metric_scale_categories",
                        }
                        break
            if (manifest_id, field) in ((EXERCISE, MYOTEST_SCORE), (EXERCISE, MYOTEST_OVERALL)):
                point = field == MYOTEST_SCORE
                prefix = "score" if point else "overall_score"
                category = "score" if point else "overall"
                detail["sql"] = {
                    "table": "running_dynamics_points" if point else "running_dynamics_ratings",
                    "column": prefix,
                    "category_column": category + "_category",
                    "status_column": category + "_status",
                    "scale_id_column": prefix + "_scale_id",
                    "category_code_column": prefix + "_category_code",
                    "category_table": "metric_scale_categories",
                }
        return detail
    return overview(schemas, status, cache.manifests_with_records())

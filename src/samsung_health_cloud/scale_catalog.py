"""Flat SQL representation of confirmed category definitions."""

import hashlib
import json

from .metric_scales import STRESS_VARIANT
from .samsung_field_dictionary import CATEGORY_SCALES, AgesScale, CategoryScale
from .semantics import SEMANTICS


def scales():
    result = dict(CATEGORY_SCALES)
    for key, semantic in SEMANTICS.items():
        if key not in result and "enum" in semantic:
            source = semantic.get("provenance", {}).get(
                "source", "Samsung Health Cloud metric registry"
            )
            result[key] = CategoryScale(
                "samsung_" + key[1].replace(".", "_"), 1, semantic["enum"], source
            )
    result[("com.samsung.shealth.alerted_heart_rate", "tag_id")] = CategoryScale(
        "samsung_heart_rate_alert_type",
        1,
        {21314: "high", 21315: "low"},
        "Samsung Health Cloud metric registry",
    )
    return result


def scale_id(key, scale):
    if key == (STRESS_VARIANT.manifest_id, STRESS_VARIANT.field):
        return STRESS_VARIANT.scale_id
    description = scale.describe()
    rules = [
        {
            k: v
            for k, v in item.items()
            if k
            in ("code", "label", "minimum", "maximum", "minimum_inclusive", "maximum_inclusive")
        }
        for item in description["ordered_categories"]
    ]
    data = [
        *key,
        scale.revision,
        getattr(scale, "source_version", None),
        rules,
        getattr(scale, "invalid_codes", ()),
        getattr(scale, "missing_codes", ()),
    ]
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def category_values(key, scale, value, version=None, *, identifier=None):
    category = (
        scale.decode(value, version) if isinstance(scale, CategoryScale) else scale.decode(value)
    )
    code = None
    if category.status == "rated":
        if isinstance(scale, CategoryScale):
            code = str(int(value)) if value == int(value) else str(value)
        elif key == (STRESS_VARIANT.manifest_id, STRESS_VARIANT.field):
            code = STRESS_VARIANT.classify(value)[1]
        else:
            code = str(
                next(
                    i
                    for i, item in enumerate(scale.describe()["ordered_categories"])
                    if item["label"] == category.label
                )
            )
    return category.label, category.status, identifier or scale_id(key, scale), code


def catalog_rows():
    for key, scale in scales().items():
        if isinstance(scale, AgesScale):
            continue
        if key == (STRESS_VARIANT.manifest_id, STRESS_VARIANT.field):
            yield from ((*row, None) for row in STRESS_VARIANT.rows())
            continue
        desc = scale.describe()
        for i, item in enumerate(desc["ordered_categories"]):
            code = str(item["code"]) if isinstance(scale, CategoryScale) else str(i)
            yield (
                scale_id(key, scale),
                *key,
                "code" if isinstance(scale, CategoryScale) else "score",
                code,
                item["label"],
                None,
                item.get("minimum"),
                item.get("maximum"),
                int(item["minimum_inclusive"]) if "minimum_inclusive" in item else None,
                int(item["maximum_inclusive"]) if "maximum_inclusive" in item else None,
                None if isinstance(scale, CategoryScale) else "score",
                scale.evidence,
                scale.revision,
                item.get("color"),
                None,
                getattr(scale, "source_version", None),
            )

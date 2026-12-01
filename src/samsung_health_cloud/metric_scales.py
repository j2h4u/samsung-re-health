"""Source-backed score classification and effective scale definitions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import cached_property

from .measurement_values import is_measurement_number
from .metric_forms import AGES, STRESS
from .stored_payloads import decode_payload

SOURCE = "Samsung Health Android 7.1.4.003"


@dataclass(frozen=True)
class Variant:
    manifest_id: str
    field: str
    input_basis: str
    thresholds: tuple
    labels: tuple
    codes: tuple
    unit: str
    upper_inclusive: bool = False
    light: tuple = (None, None, None, None)
    dark: tuple = (None, None, None, None)
    label_ru: tuple = (None, None, None, None)

    @cached_property
    def scale_id(self):
        canonical = json.dumps(
            [self.manifest_id, self.field, 1, self.input_basis, self.thresholds],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def rows(self):
        bounds = self.thresholds
        for i, code in enumerate(self.codes):
            lower = bounds[i - 1] if i else 0
            upper = (
                bounds[i]
                if i < len(bounds)
                else (
                    100 if (self.input_basis == "percent" or self.manifest_id == STRESS) else None
                )
            )
            yield (
                self.scale_id,
                self.manifest_id,
                self.field,
                self.input_basis,
                code,
                self.labels[i],
                self.label_ru[i],
                lower,
                upper,
                int(not self.upper_inclusive or i == 0),
                int(self.upper_inclusive or i == len(bounds)) if upper is not None else None,
                self.unit,
                SOURCE,
                1,
                self.light[i],
                self.dark[i],
            )

    def classify(self, value):
        if value is None:
            return None, None, "missing"
        if (
            not is_measurement_number(value)
            or value < 0
            or ((self.input_basis == "percent" or self.manifest_id == STRESS) and value > 100)
        ):
            return None, None, "unknown" if self.manifest_id == STRESS else "invalid"
        for i, bound in enumerate(self.thresholds):
            if value < bound or (self.upper_inclusive and value == bound):
                return self.labels[i], self.codes[i], "rated"
        return self.labels[-1], self.codes[-1], "rated"


AGES_LABELS = ("Low", "Adequate", "High", "Very high")
AGES_CODES = ("low", "adequate", "high", "very_high")
AGES_PERCENT_THRESHOLDS = (25, 50, 75)
AGES_LABELS_RU = ("Низкий", "Достаточный", "Высокий", "Очень высокий")
AGES_LIGHT = ("#3FA2FF", "#3CB50D", "#F7B500", "#FF783C")
AGES_DARK = ("#049FFF", "#46CD12", "#FFEC16", "#FF7419")

STRESS_VARIANT = Variant(
    STRESS,
    "binning_data.score",
    "score",
    (10, 20, 80),
    ("Relaxed", "Low", "Moderate", "High"),
    ("relaxed", "low", "moderate", "high"),
    "score",
    upper_inclusive=True,
    light=("blue", "green", "yellow", "orange"),
)


def ages_variant(record):
    raw = record.get("level_boundary")
    if raw is None:
        bounds = None
    else:
        try:
            bounds = decode_payload(raw)
        except (ValueError, TypeError, RecursionError):
            return None
        if not isinstance(bounds, list) or any(type(x) is not int or x < 0 for x in bounds):
            return None
        if len(bounds) == 5 and any(a >= b for a, b in zip(bounds, bounds[1:], strict=False)):
            return None
    basis = "score" if bounds is not None and len(bounds) == 5 else "percent"
    return Variant(
        AGES,
        "score",
        basis,
        tuple(bounds[1:4]) if basis == "score" else AGES_PERCENT_THRESHOLDS,
        AGES_LABELS,
        AGES_CODES,
        "score" if basis == "score" else "percent",
        light=AGES_LIGHT,
        dark=AGES_DARK,
        label_ru=AGES_LABELS_RU,
    )


def resolve_ages(record):
    variant = ages_variant(record)
    if variant is None:
        return None, None, "invalid", None
    label, code, status = variant.classify(record.get(variant.input_basis))
    return label, code, status, variant

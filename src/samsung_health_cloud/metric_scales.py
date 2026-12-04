"""Source-backed score classification and effective scale definitions."""

from __future__ import annotations

import hashlib
import itertools
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import cast

from .measurement_values import is_measurement_number
from .metric_forms import AGES, STRESS
from .stored_payloads import decode_payload

SOURCE = "Samsung Health Android 7.1.4.003"
_MAX_PERCENT = 100
_AGES_BOUNDARY_COUNT = 5


@dataclass(frozen=True)
class Variant:
    manifest_id: str
    field: str
    input_basis: str
    thresholds: tuple[int | float, ...]
    labels: tuple[str, ...]
    codes: tuple[str, ...]
    unit: str
    upper_inclusive: bool = False
    light: tuple[str | None, ...] = (None, None, None, None)
    dark: tuple[str | None, ...] = (None, None, None, None)
    label_ru: tuple[str | None, ...] = (None, None, None, None)

    @cached_property
    def scale_id(self) -> str:
        canonical = json.dumps(
            [self.manifest_id, self.field, 1, self.input_basis, self.thresholds],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def rows(self) -> Iterator[tuple[object, ...]]:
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

    def classify(self, value: object) -> tuple[str | None, str | None, str]:
        if value is None:
            return None, None, "missing"
        if (
            not is_measurement_number(value)
            or value < 0
            or (self._is_percent_bounded() and value > _MAX_PERCENT)
        ):
            return None, None, "unknown" if self.manifest_id == STRESS else "invalid"
        for i, bound in enumerate(self.thresholds):
            if self._before_bound(value, bound):
                return self.labels[i], self.codes[i], "rated"
        return self.labels[-1], self.codes[-1], "rated"

    def _is_percent_bounded(self) -> bool:
        return self.input_basis == "percent" or self.manifest_id == STRESS

    def _before_bound(self, value: int | float, bound: int | float) -> bool:
        return value < bound or (self.upper_inclusive and value == bound)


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


def ages_variant(record: Mapping[str, object]) -> Variant | None:
    raw = record.get("level_boundary")
    try:
        bounds = _ages_bounds(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    basis = "score" if bounds is not None and len(bounds) == _AGES_BOUNDARY_COUNT else "percent"
    return Variant(
        AGES,
        "score",
        basis,
        tuple(bounds[1:4]) if bounds is not None and basis == "score" else AGES_PERCENT_THRESHOLDS,
        AGES_LABELS,
        AGES_CODES,
        "score" if basis == "score" else "percent",
        light=AGES_LIGHT,
        dark=AGES_DARK,
        label_ru=AGES_LABELS_RU,
    )


def _ages_bounds(raw: object) -> list[int] | None:
    if raw is None:
        return None
    decoded = decode_payload(raw)
    if not isinstance(decoded, list):
        raise ValueError("Invalid AGEs boundaries")
    bounds: list[int] = []
    for item in cast("list[object]", decoded):
        if type(item) is not int or item < 0:
            raise ValueError("Invalid AGEs boundaries")
        bounds.append(item)
    if len(bounds) == _AGES_BOUNDARY_COUNT and any(a >= b for a, b in itertools.pairwise(bounds)):
        raise ValueError("Invalid AGEs boundaries")
    return bounds


def resolve_ages(
    record: Mapping[str, object],
) -> tuple[str | None, str | None, str, Variant | None]:
    variant = ages_variant(record)
    if variant is None:
        return None, None, "invalid", None
    label, code, status = variant.classify(record.get(variant.input_basis))
    return label, code, status, variant

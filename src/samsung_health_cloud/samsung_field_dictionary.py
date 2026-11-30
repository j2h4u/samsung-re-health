"""Confirmed Samsung field meanings and version-specific conversions."""

from dataclasses import dataclass
from typing import Callable

from .metric_forms import EXERCISE


@dataclass(frozen=True)
class VersionConversion:
    version: int
    minimum: float
    maximum: float | None
    transform: Callable[[int | float], int | float] | None = None


@dataclass(frozen=True)
class FieldDefinition:
    unit: str
    title: str
    description: str
    conversions: tuple[VersionConversion, ...]
    evidence: str

    @property
    def source_versions(self) -> tuple[int, ...]:
        return tuple(rule.version for rule in self.conversions)


def myotest_field_path(data_type: str) -> str:
    return f"additional_internal.Myotest.{data_type}.chart_data.value"


def _times_100(value: int | float) -> int | float:
    return value * 100


def _thousandth(value: int | float) -> int | float:
    return value / 1000


FIELD_DICTIONARY = {
    (EXERCISE, myotest_field_path("asymmetry")): FieldDefinition(
        "%",
        "Asymmetry",
        "Difference in impact between the left and right legs.",
        (VersionConversion(2, -1, 1, _times_100),),
        "Samsung Health Android 7.1.4.003; Myotest Core Features",
    ),
    (EXERCISE, myotest_field_path("effective_contact_time")): FieldDefinition(
        "ms",
        "Ground contact time",
        "Time each foot spends in contact with the ground.",
        (VersionConversion(2, 0, None),),
        "Samsung Health Android 7.1.4.003; Myotest Core Features",
    ),
    (EXERCISE, myotest_field_path("effective_flight_time")): FieldDefinition(
        "ms",
        "Flight time",
        "Time from toe-off to the other foot's touchdown.",
        (VersionConversion(2, 0, None),),
        "Samsung Health Android 7.1.4.003; Myotest Core Features",
    ),
    (EXERCISE, myotest_field_path("regularity")): FieldDefinition(
        "1",
        "Regularity",
        "Consistency of running over time.",
        (VersionConversion(2, 0, 1),),
        "Samsung Health Android 7.1.4.003; Myotest Core Features",
    ),
    (EXERCISE, myotest_field_path("undulation")): FieldDefinition(
        "cm",
        "Vertical oscillation",
        "Vertical movement of the center of mass.",
        (VersionConversion(2, 0, None, _times_100),),
        "Samsung Health Android 7.1.4.003; Myotest Core Features",
    ),
    (EXERCISE, myotest_field_path("stiffness")): FieldDefinition(
        "kNm",
        "Stiffness",
        "Elastic energy storage and return in the lower limbs.",
        (VersionConversion(2, 0, None, _thousandth),),
        "Samsung Health Android 7.1.4.003; Myotest Core Features",
    ),
}


def myotest_value_fields() -> dict[str, FieldDefinition]:
    """Select only the published exercise/Myotest chart value shape."""
    prefix = "additional_internal.Myotest."
    suffix = ".chart_data.value"
    result = {}
    for (manifest, field), definition in FIELD_DICTIONARY.items():
        if manifest == EXERCISE and field.startswith(prefix) and field.endswith(suffix):
            data_type = field[len(prefix) : -len(suffix)]
            if data_type and "." not in data_type:
                result[data_type] = definition
    return result


def myotest_field(manifest_id: str, field: str) -> FieldDefinition | None:
    if manifest_id != EXERCISE:
        return None
    return next(
        (
            definition
            for data_type, definition in myotest_value_fields().items()
            if myotest_field_path(data_type) == field
        ),
        None,
    )

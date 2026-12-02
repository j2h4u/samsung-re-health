"""Confirmed Samsung field meanings and version-specific conversions."""

from dataclasses import dataclass
from typing import Callable, ClassVar, NamedTuple, NotRequired, Required, TypedDict, cast

from .measurement_values import is_measurement_number
from .metric_forms import AGES, EXERCISE, STRESS, VITALS
from .metric_scales import (
    AGES_CODES,
    AGES_DARK,
    AGES_LABELS,
    AGES_LABELS_RU,
    AGES_LIGHT,
    AGES_PERCENT_THRESHOLDS,
    STRESS_VARIANT,
)


class Category(NamedTuple):
    label: str | None
    status: str


class CategoryEntry(TypedDict, total=False):
    code: int | str
    label: Required[str]
    label_ru: str
    color: str | None
    color_light: str
    color_dark: str
    minimum: int | float
    maximum: int | float
    minimum_inclusive: bool
    maximum_inclusive: bool


class ScaleDescription(TypedDict):
    name: str
    revision: int
    evidence: str
    ordered_categories: list[CategoryEntry]
    source_version: NotRequired[int | None]
    source_kind: NotRequired[str]
    invalid_codes: NotRequired[list[int]]
    missing_codes: NotRequired[list[int]]
    classification: NotRequired[dict[str, object]]


@dataclass(frozen=True)
class CategoryScale:
    name: str
    revision: int
    labels: dict[int, str]
    evidence: str
    source_version: int | None = None
    colors: dict[int, str] | None = None
    invalid_codes: tuple[int, ...] = ()
    missing_codes: tuple[int, ...] = ()

    def decode(self, code: object, version: object = None) -> Category:
        if code is None or code in self.missing_codes:
            return Category(None, "missing")
        if self.source_version is not None and (
            type(version) is not int or version != self.source_version
        ):
            return Category(None, "unknown")
        if type(code) not in (int, float):
            return Category(None, "unknown")
        if code in self.invalid_codes:
            return Category(None, "invalid")
        label = self._label(code)
        return Category(label, "rated" if label is not None else "unknown")

    def _label(self, code: object) -> str | None:
        return next((label for key, label in self.labels.items() if key == code), None)

    def describe(self) -> ScaleDescription:
        description: ScaleDescription = {
            "name": self.name,
            "revision": self.revision,
            "source_version": self.source_version,
            "evidence": self.evidence,
            "ordered_categories": [
                cast(
                    "CategoryEntry",
                    {
                        "code": code,
                        "label": label,
                        **({"color": self.colors[code]} if self.colors else {}),
                    },
                )
                for code, label in self.labels.items()
            ],
            "invalid_codes": list(self.invalid_codes),
        }
        if self.missing_codes:
            description["missing_codes"] = list(self.missing_codes)
        return description


@dataclass(frozen=True)
class ScoreCategoryScale:
    name: str
    revision: int
    labels: dict[int | float, str]
    colors: dict[int | float, str | None]
    evidence: str
    upper_inclusive: bool = True

    def _includes_upper(self, upper: int | float) -> bool:
        return self.upper_inclusive or upper == next(reversed(self.labels))

    def decode(self, score: object) -> Category:
        if self.name == "samsung_stress_display":
            label, _, status = STRESS_VARIANT.classify(score)
            return Category(label, status)
        if score is None:
            return Category(None, "missing")
        if is_measurement_number(score) and score >= 0:
            for upper, label in self.labels.items():
                if score < upper or (score == upper and self._includes_upper(upper)):
                    return Category(label, "rated")
        return Category(None, "unknown")

    def describe(self) -> ScaleDescription:
        entries: list[CategoryEntry] = []
        lower: int | float = 0
        for upper, label in self.labels.items():
            entries.append(
                cast(
                    "CategoryEntry",
                    {
                        "label": label,
                        **({"color": self.colors[upper]} if upper in self.colors else {}),
                        "minimum": lower,
                        "minimum_inclusive": not entries or not self.upper_inclusive,
                        "maximum": upper,
                        "maximum_inclusive": self._includes_upper(upper),
                    },
                )
            )
            lower = upper
        return {
            "name": self.name,
            "revision": self.revision,
            "source_kind": "derived_from_score",
            "evidence": self.evidence,
            "ordered_categories": entries,
        }


@dataclass(frozen=True)
class AgesScale:
    name: str = "samsung_ages_display"
    revision: int = 1
    labels: ClassVar[dict[int, str]] = dict(enumerate(AGES_LABELS))

    def describe(self) -> ScaleDescription:
        return {
            "name": self.name,
            "revision": self.revision,
            "source_kind": "derived_from_score_or_chart_percent",
            "evidence": "Samsung Health Android 7.1.4.003",
            "ordered_categories": [
                cast(
                    "CategoryEntry",
                    {
                        "code": code,
                        "label": label,
                        "label_ru": ru,
                        "color_light": light,
                        "color_dark": dark,
                    },
                )
                for code, label, ru, light, dark in zip(
                    AGES_CODES, AGES_LABELS, AGES_LABELS_RU, AGES_LIGHT, AGES_DARK, strict=True
                )
            ],
            "classification": {
                "score": {
                    "input": "score",
                    "threshold_field": "level_boundary",
                    "rule": "Use the middle three boundaries from the day's five-value list. "
                    "Each threshold starts the next category.",
                },
                "percent": {
                    "input": "percent",
                    "thresholds": list(AGES_PERCENT_THRESHOLDS),
                    "rule": "Use the chart percentage when the source supplies no five-value list. "
                    "Each threshold starts the next category.",
                },
            },
        }


MYOTEST_SCORE = "additional_internal.Myotest.*.chart_data.score"
MYOTEST_OVERALL = "additional_internal.Myotest.*.overall_score"
_MYOTEST_SCALE = CategoryScale(
    "myotest_running_technique",
    1,
    {0: "Improve", 1: "Good", 2: "Great"},
    "Samsung Health Android 7.1.4.003",
    source_version=2,
    colors={0: "orange", 1: "green", 2: "blue"},
    invalid_codes=(3,),
)
CATEGORY_SCALES: dict[tuple[str, str], CategoryScale | ScoreCategoryScale | AgesScale] = {
    (AGES, "score"): AgesScale(),
    ("com.samsung.health.food_intake", "meal_type"): CategoryScale(
        "samsung_meal_type",
        1,
        {
            100001: "Breakfast",
            100002: "Lunch",
            100003: "Dinner",
            100004: "Morning snack",
            100005: "Afternoon snack",
            100006: "Evening snack",
        },
        "https://developer.samsung.com/health/android/data/api-reference/constant-values.html#com.samsung.android.sdk.healthdata.HealthConstants.FoodIntake",
    ),
    ("com.samsung.health.ecg", "classification"): CategoryScale(
        "samsung_ecg_classification",
        1,
        {
            0: "POOR_RECORDING",
            1: "SINUS_RHYTHM",
            11: "SINUS_RHYTHM_WITH_HIGH_HEART_RATE",
            2: "ATRIAL_FIBRILLATION",
            12: "ATRIAL_FIBRILLATION_WITH_HIGH_HEART_RATE",
            3: "INCONCLUSIVE_OTHER",
            4: "INCONCLUSIVE_OTHER",
            6: "INCONCLUSIVE_OTHER",
            5: "INCONCLUSIVE_HEART_RATE_OUT_OF_RANGE",
            7: "INCONCLUSIVE_HEART_RATE_OUT_OF_RANGE",
            8: "INCONCLUSIVE_HEART_RATE_OUT_OF_RANGE",
        },
        "Samsung Health Android 7.1.4.003, EcgDataTypeHandler.getResultClassification and static mapping",
    ),
    ("com.samsung.health.respiratory_rate", "is_outlier"): CategoryScale(
        "samsung_respiratory_rate_outlier",
        1,
        {0: "not flagged", 1: "outlier"},
        "Samsung Health Cloud metric registry",
    ),
    (EXERCISE, "exercise_type"): CategoryScale(
        "samsung_exercise_type",
        1,
        {
            0: "Custom",
            1001: "Walking",
            1002: "Running",
            8002: "Dancing",
            11009: "Roller skating",
            12001: "Aerobics",
            13001: "Hiking",
            15005: "Treadmill",
        },
        "https://developer.samsung.com/health/android/data/api-reference/EXERCISE_TYPE.html",
    ),
    **{
        (VITALS, f"{field}_level_pos"): CategoryScale(
            "samsung_vitals_personal_range",
            1,
            {
                **dict.fromkeys(range(6), "Below personal range"),
                **dict.fromkeys(range(6, 15), "Within personal range"),
                **dict.fromkeys(range(15, 21), "Above personal range"),
            },
            "Samsung Health Android 7.1.4.003, VitalsDayData factor status methods",
            missing_codes=(-1,),
        )
        for field in ("shr", "shrv", "spo2", "respiratory_rate", "skin_temp")
    },
    ("com.samsung.health.antioxidant", "antioxidant"): ScoreCategoryScale(
        "samsung_antioxidant_index",
        1,
        {50: "Very low", 75: "Low", 100: "Adequate"},
        {},
        "https://www.samsung.com/uk/apps/samsung-health/",
        upper_inclusive=False,
    ),
    (STRESS, "binning_data.score"): ScoreCategoryScale(
        "samsung_stress_display",
        1,
        dict(zip((*STRESS_VARIANT.thresholds, 100), STRESS_VARIANT.labels, strict=True)),
        dict(zip((*STRESS_VARIANT.thresholds, 100), STRESS_VARIANT.light, strict=True)),
        "Samsung Health Android 7.1.4.003, StressLevel and tracker display",
    ),
    (EXERCISE, MYOTEST_SCORE): _MYOTEST_SCALE,
    (EXERCISE, MYOTEST_OVERALL): _MYOTEST_SCALE,
    ("com.samsung.shealth.activity_level", "activity_level"): CategoryScale(
        "samsung_activity_intensity",
        1,
        {180002: "sedentary", 180003: "low active", 180004: "active", 180005: "very active"},
        "Samsung Health Cloud metric registry",
    ),
}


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
    result: dict[str, FieldDefinition] = {}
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

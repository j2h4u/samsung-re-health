"""Field semantics backed by explicit, reviewable sources.

Manifest-specific definitions take priority. Samsung's documented common
measurement fields are then matched by exact field name across manifests.
Unknown fields deliberately keep raw names and receive neutral statistics
instead of inferred medical meaning.
"""

from __future__ import annotations

from typing import NotRequired, TypedDict, Unpack, cast

from .metric_forms import (
    CARDIO,
    CARDIO_DAILY,
    FITNESS_INDEX,
    FITNESS_MISSION,
    HEART_HEALTH_SCORE,
    VITALS,
)
from .samsung_field_dictionary import CATEGORY_SCALES, CategoryScale


class Provenance(TypedDict):
    status: str
    source: str
    caveat: NotRequired[str]
    apk_version: NotRequired[str]
    apk_sha256: NotRequired[str]


class ValidRange(TypedDict):
    minimum: float | None
    maximum: float | None


class FieldSemantics(TypedDict):
    meaning: str
    provenance: Provenance
    unit: NotRequired[str]
    enum: NotRequired[dict[int, str]]
    enum_exhaustive: NotRequired[bool]
    valid_range: NotRequired[ValidRange]
    max_length: NotRequired[int]


class OfficialOptions(TypedDict, total=False):
    unit: str | None
    enum: dict[int, str] | None
    enum_exhaustive: bool
    valid_range: tuple[float | None, float | None] | None
    max_length: int | None


COMMON = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.Common.html"
SESSION = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.SessionMeasurement.html"
SLEEP = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.Sleep.html"
SLEEP_STAGE = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.SleepStage.html"
HEART_RATE = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.HeartRate.html"
OXYGEN = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.OxygenSaturation.html"
EXERCISE = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.Exercise.html"
NUTRITION_SOURCE = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.Nutrition.html"
STEPS = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.StepDailyTrend.html"
WEIGHT = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.Weight.html"


def _official(
    meaning: str,
    source: str,
    **options: Unpack[OfficialOptions],
) -> FieldSemantics:
    result: FieldSemantics = {
        "meaning": meaning,
        "provenance": {
            "status": "official_documentation",
            "source": source,
        },
    }
    if (unit := options.get("unit")) is not None:
        result["unit"] = unit
    if (enum := options.get("enum")) is not None:
        result["enum"] = enum
        result["enum_exhaustive"] = options.get("enum_exhaustive", True)
    if (valid_range := options.get("valid_range")) is not None:
        result["valid_range"] = {"minimum": valid_range[0], "maximum": valid_range[1]}
    if (max_length := options.get("max_length")) is not None:
        result["max_length"] = max_length
    return result


def _apk(
    meaning: str,
    source: str,
    *,
    unit: str | None = None,
    enum: dict[int, str] | None = None,
) -> FieldSemantics:
    result: FieldSemantics = {
        "meaning": meaning,
        "provenance": {
            "status": "apk_decompiled",
            "source": source,
            "apk_version": "7.00.6.003",
            "apk_sha256": "a778cb804a4c0ad03d540d027fb3d473d2b54451468fb03f32f6c457831e3554",
            "caveat": "JADX output is reconstructed; important semantics require a clear call path.",
        },
    }
    if unit is not None:
        result["unit"] = unit
    if enum is not None:
        result["enum"] = enum
    return result


def _convention(meaning: str, source: str, *, unit: str | None = None) -> FieldSemantics:
    result: FieldSemantics = {
        "meaning": meaning,
        "provenance": {
            "status": "official_schema_convention",
            "source": source,
            "caveat": "Samsung documents this common field name, but this private manifest's formal inheritance is not public.",
        },
    }
    if unit is not None:
        result["unit"] = unit
    return result


def _registry(
    meaning: str, *, unit: str | None = None, enum: dict[int, str] | None = None
) -> FieldSemantics:
    result: FieldSemantics = {
        "meaning": meaning,
        "provenance": {
            "status": "samsung_manifest_registry",
            "source": "Samsung manifest metadata in the local metric registry",
        },
    }
    if unit is not None:
        result["unit"] = unit
    if enum is not None:
        result["enum"] = enum
        result["enum_exhaustive"] = True
    return result


APK_SLEEP_ITEM = "com.samsung.android.app.shealth.sleep.data.SleepItem"
APK_SCORE_FACTORS = "com.samsung.android.app.shealth.sleep.data.ScoreFactors"
APK_SCORE_MAPPING = f"{APK_SLEEP_ITEM}#L145-L179 + {APK_SCORE_FACTORS}#L179-L193"

ENERGY_SCORE = "com.samsung.shealth.vitality_score"
SLEEP_COMBINED = "com.samsung.shealth.sleep_combined"
BLOOD_PRESSURE = "com.samsung.health.blood_pressure"
SKIN_TEMPERATURE = "com.samsung.health.skin_temperature"
NUTRITION = "com.samsung.health.nutrition"
FOOD_INFO = "com.samsung.health.food_info"
FOOD_INTAKE = "com.samsung.health.food_intake"
FOOD_INFO_SOURCE = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.FoodInfo.html"
FOOD_INTAKE_SOURCE = "https://developer.samsung.com/health/android/data/api-reference/com/samsung/android/sdk/healthdata/HealthConstants.FoodIntake.html"
FOOD_SERVING_BASIS = {
    "status": "apk_decompiled",
    "source": "Samsung Health NutritionDataTypeHandler.updateDataPoint and getAmount; FoodDishEntity and its Food Info writer",
    "apk_version": "7.1.4.003",
}
EXERCISE_MAX_HEART_RATE = "com.samsung.shealth.exercise.max_heart_rate"
VITALS_MEASUREMENTS = {
    "shr": ("sleeping heart rate", "bpm"),
    "shrv": ("sleeping heart rate variability", "ms"),
    "spo2": ("sleeping blood oxygen saturation", "percent"),
    "respiratory_rate": ("sleeping respiratory rate", "breaths/min"),
    "skin_temp": ("sleeping skin temperature", "°C"),
}
SCALAR_MISSING_VALUES = {
    (BLOOD_PRESSURE, "mean"): 0,
    (VITALS, "skin_temp_baseline"): -1,
    **{
        (VITALS, f"{field}_{suffix}"): -1
        for field in VITALS_MEASUREMENTS
        for suffix in ("average", "baseline_min", "baseline_max")
    },
}
ENERGY_SCORE_COMPONENTS = {
    "sleep_score": "Sleep",
    "activity_score": "Activity",
    "shr_score": "Sleeping heart rate",
    "shrv_score": "Sleeping heart rate variability",
}

SEMANTICS: dict[tuple[str, str], FieldSemantics] = {
    **{
        (manifest, field): FieldSemantics(
            meaning=meaning,
            unit="count",
            provenance={
                "status": "apk_decompiled",
                "source": "Samsung Health 7.1.4.003, " + source,
                "caveat": "The separate step streams can overlap; do not sum them as independent totals.",
            },
        )
        for manifest, field, meaning, source in (
            (
                "com.samsung.health.step_count",
                "run_step",
                "Running steps in this Samsung step record",
                "SContextPedometerData.makeHealthData",
            ),
            (
                "com.samsung.health.step_count",
                "walk_step",
                "Walking steps in this Samsung step record",
                "SContextPedometerData.makeHealthData",
            ),
            (
                "com.samsung.shealth.tracker.pedometer_day_summary",
                "run_step_count",
                "Samsung daily running step count",
                "StepData.getRunStepCount and pedometer summary writer",
            ),
            (
                "com.samsung.shealth.tracker.pedometer_day_summary",
                "walk_step_count",
                "Samsung daily walking step count",
                "StepData.getWalkStepCount and pedometer summary writer",
            ),
        )
    },
    ("com.samsung.health.floors_climbed", "floor"): _registry(
        "Floors climbed in this Samsung record", unit="count"
    ),
    ("com.samsung.health.advanced_glycation_endproduct", "percent"): {
        "meaning": "Samsung AGEs score percentage used in its charts; definition is not established",
        "unit": "percent",
        "provenance": {
            "status": "apk_decompiled",
            "source": "Samsung Health Android 7.1.4.003, TrackerAgeScoreData.getScorePercent and gm40.a",
            "caveat": "The denominator and whether this represents a population percentile are unconfirmed.",
        },
    },
    **{
        (FOOD_INFO, field): cast(
            "FieldSemantics",
            {
                "meaning": f"Food information per recorded serving: {label}",
                "unit": unit,
                "provenance": FOOD_SERVING_BASIS,
            },
        )
        for field, label, unit in (
            *(
                (field, field.replace("_", " "), "g")
                for field in (
                    "total_fat",
                    "saturated_fat",
                    "polysaturated_fat",
                    "monosaturated_fat",
                    "trans_fat",
                    "carbohydrate",
                    "dietary_fiber",
                    "sugar",
                    "added_sugar",
                    "protein",
                )
            ),
            *((field, field, "mg") for field in ("cholesterol", "sodium", "potassium")),
            *(
                (
                    field,
                    field.replace("_", " ") + " as percentage of recommended daily intake",
                    "percent",
                )
                for field in ("calcium", "iron", "vitamin_a", "vitamin_c", "vitamin_d")
            ),
        )
    },
    (FOOD_INFO, "calorie"): {
        "meaning": "Food energy in kilocalories per recorded serving",
        "unit": "kcal",
        "provenance": {
            "status": "observed_local_payload",
            "source": "Linked default-serving and gram food-intake records agree with the food-info calories and recorded serving size",
        },
    },
    (FOOD_INFO, "default_number_of_serving_unit"): _registry(
        "Default number of serving units", unit="count"
    ),
    (FOOD_INFO, "metric_serving_amount"): _official(
        "Serving quantity; its unit is supplied in metric_serving_unit", FOOD_INFO_SOURCE
    ),
    (FOOD_INFO, "metric_serving_unit"): _official(
        "Unit for metric_serving_amount: g or ml", FOOD_INFO_SOURCE
    ),
    (FOOD_INTAKE, "amount"): _official(
        "Entered food quantity; its unit is supplied in unit", FOOD_INTAKE_SOURCE
    ),
    (FOOD_INTAKE, "unit"): {
        "meaning": "Quantity unit code: 120001 default serving, 120002 gram, 120003 ounce, 120004 kilocalorie, 120005 millilitre, -1 undefined; other codes are unknown",
        "provenance": {
            "status": "apk_decompiled",
            "source": "Samsung Health TrackerFoodDetailItem.p uses tracker_food_ml for 120005; other documented codes are in HealthConstants.FoodIntake",
            "apk_version": "7.1.4.003",
        },
    },
    (FOOD_INTAKE, "calorie"): _official(
        "Total calories of the meal", FOOD_INTAKE_SOURCE, unit="kcal"
    ),
    ("com.samsung.health.ecg", "sample_count"): _registry(
        "Number of samples in Samsung ECG recording", unit="count"
    ),
    **{
        ("com.samsung.shealth.activity.day_summary", field): _registry(meaning, unit=unit)
        for field, meaning, unit in (
            ("walk_time", "Samsung daily walking time", "ms"),
            ("run_time", "Samsung daily running time", "ms"),
            ("floor_count", "Samsung daily floor count", "count"),
            ("move_hourly_count", "Samsung daily move hourly count", "count"),
            ("exercise_time_target", "Samsung daily exercise time goal", "min"),
            ("exercise_calorie_target", "Samsung daily exercise calorie goal", "kcal"),
            ("dynamic_active_time_target", "Samsung daily dynamic active time goal", "min"),
            ("floors_target", "Samsung daily floors goal", "count"),
            ("move_hourly_target", "Samsung daily move hourly goal", "count"),
        )
    },
    ("com.samsung.shealth.activity.day_summary", "longest_active_time"): {
        "meaning": "Samsung longest active period during the day",
        "unit": "ms",
        "provenance": {
            "status": "apk_decompiled",
            "source": "Samsung Health 7.1.4.003 ActivityDaySummary and activity aggregation",
            "caveat": "APK bytecode shows this duration derived from activity session times.",
        },
    },
    ("com.samsung.shealth.activity.day_summary", "extra_data.hourlyDataList.moveHourly"): {
        "meaning": "Samsung hourly movement flag: 0 means false, 1 means true, NULL means absent",
        "unit": "boolean",
        "provenance": {
            "status": "apk_decompiled",
            "source": "Samsung Health DaHourlyData and DaTrackChartView",
        },
    },
    **{
        ("com.samsung.shealth.alerted_heart_rate", field): _registry(meaning, unit="bpm")
        for field, meaning in (
            ("threshold", "Samsung alert threshold"),
            ("heart_rate", "Samsung alert interval mean heart rate"),
            ("min", "Samsung alert interval minimum heart rate"),
            ("max", "Samsung alert interval maximum heart rate"),
        )
    },
    **{
        ("com.samsung.shealth.calories_burned", field): _registry(meaning, unit="kcal")
        for field, meaning in (
            ("active_calorie", "Samsung calories burned during active time, BMR applied"),
            ("rest_calorie", "Samsung calories burned during rest time, BMR applied"),
            ("tef_calorie", "Samsung thermic effect of food"),
        )
    },
    ("com.samsung.shealth.calories_burned", "total_exercise_calories"): {
        "meaning": "Samsung reported exercise calories; not total daily calories",
        "unit": "kcal",
        "provenance": {
            "status": "apk_decompiled",
            "source": "CaloriesBurnedData.createHealthData writes exerciseCalorie to total_exercise_calories",
            "apk_version": "7.1.4.003",
            "caveat": "JADX output is reconstructed; the field is absent from the manifest XML.",
        },
    },
    **{
        ("com.samsung.health.respiratory_rate", field): _registry(meaning, unit="breaths/min")
        for field, meaning in (
            ("average", "Average respiratory rate"),
            (
                "lower_limit",
                (
                    "Post-processed respiratory rate lower limit. Paired zero bounds were observed "
                    "as a source marker in 27 records with positive average and flag 0; "
                    "they do not establish a personal range."
                ),
            ),
            (
                "upper_limit",
                (
                    "Post-processed respiratory rate upper limit. Paired zero bounds were observed "
                    "as a source marker in 27 records with positive average and flag 0; "
                    "they do not establish a personal range."
                ),
            ),
        )
    },
    ("com.samsung.health.respiratory_rate", "is_outlier"): _registry(
        "Samsung respiratory rate outlier flag"
    ),
    **{
        (VITALS, f"{field}_{suffix}"): _registry(f"Vitals {label} ({meaning})", unit=unit)
        for field, (label, unit) in VITALS_MEASUREMENTS.items()
        for suffix, meaning in (
            ("average", "nightly average"),
            ("baseline_min", "lower bound of the personal range"),
            ("baseline_max", "upper bound of the personal range"),
        )
    },
    **{
        (VITALS, f"{field}_level_pos"): _registry(f"Samsung Vitals graph position for {label}")
        for field, (label, _) in VITALS_MEASUREMENTS.items()
    },
    (VITALS, "skin_temp_baseline"): _registry(
        "Vitals personal skin temperature baseline", unit="°C"
    ),
    **{
        (ENERGY_SCORE, field): _registry(f"Energy Score {label}", unit=unit)
        for field, label, unit in (
            ("shr_value", "sleeping heart rate measurement", "bpm"),
            ("prev_shr_avg", "previous sleeping heart rate average supplied by Samsung", "bpm"),
            ("shr_baseline_min", "sleeping heart rate personal range lower bound", "bpm"),
            ("shr_baseline_max", "sleeping heart rate personal range upper bound", "bpm"),
            ("shrv_value", "sleeping heart rate variability measurement", "ms"),
            (
                "prev_shrv_avg",
                "previous sleeping heart rate variability average supplied by Samsung",
                "ms",
            ),
            (
                "shrv_baseline_min",
                "sleeping heart rate variability personal range lower bound",
                "ms",
            ),
            (
                "shrv_baseline_max",
                "sleeping heart rate variability personal range upper bound",
                "ms",
            ),
        )
    },
    **{
        (ENERGY_SCORE, field + suffix): cast(
            "FieldSemantics",
            {
                "meaning": meaning + label,
                "unit": unit,
                "provenance": {
                    "status": "apk_decompiled",
                    "source": "Samsung Health VitalityScoreFactorDetailsActivity.C1",
                    "apk_version": "7.1.4.003",
                    "caveat": "The app displays the time in minutes and labels activity intensity in bpm; its calculation is not documented.",
                },
            },
        )
        for field, meaning, unit in (
            ("mvpa_time", "Moderate to vigorous activity time", "ms"),
            ("mvpa_impulse", "Samsung activity intensity labeled bpm", "bpm"),
        )
        for suffix, label in (
            ("", ""),
            ("_range_min", " range minimum"),
            ("_range_max", " range maximum"),
            ("_optimal_range_min", " optimal range minimum"),
            ("_optimal_range_max", " optimal range maximum"),
        )
    },
    **{
        (ENERGY_SCORE, "activity_balance" + suffix): cast(
            "FieldSemantics",
            {
                "meaning": "Samsung activity balance ratio" + label,
                "unit": "ratio",
                "provenance": {
                    "status": "observed_local_payload",
                    "source": "Activity balance agrees with short-term divided by long-term activity in 604 observed records; bounds share the chart scale.",
                },
            },
        )
        for suffix, label in (
            ("", ""),
            ("_range_min", " range minimum"),
            ("_range_max", " range maximum"),
            ("_optimal_range_min", " optimal range minimum"),
            ("_optimal_range_max", " optimal range maximum"),
        )
    },
    **{
        (ENERGY_SCORE, field): _registry(meaning)
        for field, meaning in (
            (
                "activity_balance_short_term_activity",
                "Short-term activity used in Samsung activity balance; unit unknown",
            ),
            (
                "activity_balance_long_term_activity",
                "Long-term activity used in Samsung activity balance; unit unknown",
            ),
        )
    },
    **{
        (ENERGY_SCORE, f"{field}_scale"): cast(
            "FieldSemantics",
            {
                "meaning": f"Samsung {label} chart scale parameter; measurement unit unknown",
                "provenance": {
                    "status": "apk_decompiled",
                    "source": "Samsung Health VitalityScoreFactorDetailsActivity.C1 chart rendering",
                    "apk_version": "7.1.4.003",
                },
            },
        )
        for field, label in (
            ("active_time", "active time"),
            ("mvpa_time", "MVPA time"),
            ("mvpa_impulse", "MVPA intensity"),
            ("activity_balance", "activity balance"),
        )
    },
    (EXERCISE_MAX_HEART_RATE, "at_heart_rate"): _registry(
        "Exercise aerobic threshold heart rate", unit="bpm"
    ),
    (EXERCISE_MAX_HEART_RATE, "ant_heart_rate"): _registry(
        "Exercise anaerobic threshold heart rate", unit="bpm"
    ),
    **{
        (FITNESS_MISSION, f"{component}_time_{measure}"): _registry(
            f"Fitness Index weekly mission {component} time {measure}", unit="min"
        )
        for component in ("cardiorespiratory", "strength", "endurance", "flexibility")
        for measure in ("target", "achieved")
    },
    **{
        (HEART_HEALTH_SCORE, field): _registry(label, unit="score")
        for field, label in (
            ("total_score", "Heart Health Score"),
            ("exercise_score", "Heart Health Score exercise component"),
            ("mean_arterial_pressure_score", "Heart Health Score mean arterial pressure component"),
            ("sleep_score", "Heart Health Score sleep component"),
            ("body_mass_index_score", "Heart Health Score body mass index component"),
        )
    },
    **{
        (FITNESS_INDEX, f"{field}_{suffix}"): _registry(f"{label} {period}", unit="score")
        for field, label in (
            ("afs", "Overall fitness score"),
            ("strength", "Strength score"),
            ("body_composition", "Body composition score"),
            ("endurance", "Endurance score"),
            ("cardiorespiratory", "Cardiorespiratory fitness score"),
            ("flexibility", "Flexibility score"),
        )
        for suffix, period in (
            ("agg", "after Samsung's aggregation"),
            ("daily_score", "calculated from the preceding seven days"),
        )
    },
    **{
        (CARDIO_DAILY, field): _registry(meaning, unit="score")
        for field, meaning in (
            ("accumulated_training_load", "Accumulated Daily Cardio Load for the day"),
            ("acute_training_load", "Samsung's short-term cardio load score"),
            ("chronic_training_load", "Samsung's long-term cardio load score"),
            ("recommend", "Recommended Daily Cardio Load"),
            ("recommend_lower_bound", "Lower bound of the recommended Daily Cardio Load"),
            ("recommend_upper_bound", "Upper bound of the recommended Daily Cardio Load"),
        )
    },
    **{
        (CARDIO, field): cast(
            "FieldSemantics",
            {
                "meaning": meaning,
                "unit": "min",
                "provenance": {
                    "status": "observed_local_payload",
                    "source": "22 same-time daily recovery matches, including 18 positive values; "
                    "all 512 parent values match their last binning point",
                },
            },
        )
        for field, meaning in (
            ("recovery_time", "Latest Samsung recovery time on the parent record"),
            (
                "binning_data.recovery_time",
                "Intraday Samsung recovery time at each sample timestamp",
            ),
        )
    },
    (CARDIO_DAILY, "recovery_time"): _registry(
        "Samsung's estimated recovery duration on this Daily Cardio Load record", unit="min"
    ),
    (CARDIO_DAILY, "time"): _registry(
        "Timestamp supplied by Samsung for the Daily Cardio Load record", unit="ms_since_epoch"
    ),
    **{
        (NUTRITION, field): _registry(meaning, unit=unit)
        for field, meaning, unit in (
            ("total_fat", "Total fat intake", "g"),
            ("carbohydrate", "Carbohydrate intake", "g"),
            ("protein", "Protein intake", "g"),
            ("dietary_fiber", "Dietary fiber intake", "g"),
            ("sugar", "Sugar intake", "g"),
            ("added_sugar", "Added sugar intake", "g"),
            ("saturated_fat", "Saturated fat intake", "g"),
            ("trans_fat", "Trans fat intake", "g"),
            ("monosaturated_fat", "Monounsaturated fat intake", "g"),
            ("polysaturated_fat", "Polyunsaturated fat intake", "g"),
            ("cholesterol", "Cholesterol intake", "mg"),
            ("sodium", "Sodium intake", "mg"),
            ("potassium", "Potassium intake", "mg"),
            ("calcium", "Calcium as a share of recommended daily intake", "percent"),
            ("iron", "Iron as a share of recommended daily intake", "percent"),
            ("vitamin_a", "Vitamin A as a share of recommended daily intake", "percent"),
            ("vitamin_c", "Vitamin C as a share of recommended daily intake", "percent"),
            ("vitamin_d", "Vitamin D as a share of recommended daily intake", "percent"),
        )
    },
    (NUTRITION, "calorie"): _official("Calories consumed", NUTRITION_SOURCE, unit="kcal"),
    ("com.samsung.shealth.breathing", "cycle"): _registry(
        "Number of cycles in the breathing exercise", unit="count"
    ),
    ("com.samsung.shealth.stress", "min"): _registry(
        "Samsung's minimum stress score for the session", unit="score"
    ),
    ("com.samsung.shealth.stress", "max"): _registry(
        "Samsung's maximum stress score for the session", unit="score"
    ),
    (BLOOD_PRESSURE, "systolic"): _registry("Systolic blood pressure", unit="mmHg"),
    (BLOOD_PRESSURE, "diastolic"): _registry("Diastolic blood pressure", unit="mmHg"),
    (BLOOD_PRESSURE, "mean"): _registry(
        "Mean blood pressure reported by Samsung; zero is treated as missing", unit="mmHg"
    ),
    ("com.samsung.health.exercise", "sweat_loss"): _registry(
        "Samsung's estimated sweat loss during the workout", unit="mL"
    ),
    ("com.samsung.health.oxygen_saturation", "min"): _registry(
        "Minimum SpO₂ during the session", unit="percent"
    ),
    ("com.samsung.health.oxygen_saturation", "max"): _registry(
        "Maximum SpO₂ during the session", unit="percent"
    ),
    ("com.samsung.health.oxygen_saturation", "low_duration"): _registry(
        "Time during the session with SpO₂ below 90%", unit="s"
    ),
    (SKIN_TEMPERATURE, "baseline"): _registry("Personal skin temperature baseline", unit="°C"),
    (SKIN_TEMPERATURE, "lower_bound"): _registry(
        "Lower bound of the personal skin temperature range", unit="°C"
    ),
    (SKIN_TEMPERATURE, "upper_bound"): _registry(
        "Upper bound of the personal skin temperature range", unit="°C"
    ),
    (SKIN_TEMPERATURE, "min"): _registry(
        "Minimum measured skin temperature in the session", unit="°C"
    ),
    (SKIN_TEMPERATURE, "max"): _registry(
        "Maximum measured skin temperature in the session", unit="°C"
    ),
    **{
        (ENERGY_SCORE, field): _registry(
            f"{label} component score in Samsung Energy Score", unit="score"
        )
        for field, label in ENERGY_SCORE_COMPONENTS.items()
    },
    (ENERGY_SCORE, "total_score"): _registry("Samsung Energy Score", unit="score"),
    (SLEEP_COMBINED, "sleep_cycle"): _registry("Number of sleep cycles", unit="count"),
    **{
        (SLEEP_COMBINED, field): _registry(meaning, unit="min")
        for field, meaning in (
            ("sleep_duration", "Total sleep recording time"),
            ("total_rem_duration", "Total REM sleep duration"),
            ("total_light_duration", "Total light sleep duration"),
        )
    },
    (SLEEP_COMBINED, "movement_awakening"): _registry(
        "Percentage of the sleep session spent awake", unit="percent"
    ),
    (SLEEP_COMBINED, "physical_recovery"): _registry(
        "Percentage of the sleep session spent in deep sleep", unit="percent"
    ),
    (SLEEP_COMBINED, "mental_recovery"): _registry(
        "Samsung's REM sleep consistency percentage", unit="percent"
    ),
    ("com.samsung.health.caffeine_intake", "amount"): _registry(
        "Amount of caffeine consumed", unit="mg"
    ),
    ("com.samsung.health.caffeine_intake", "unit_amount"): _registry(
        "Amount of caffeine per serving", unit="mg"
    ),
    ("com.samsung.health.water_intake", "amount"): _registry("Amount of water consumed", unit="mL"),
    ("com.samsung.health.water_intake", "unit_amount"): _registry(
        "Amount of water per serving", unit="mL"
    ),
    ("com.samsung.shealth.vitality.nap_data", "score_before"): _registry(
        "Energy score before nap", unit="score"
    ),
    ("com.samsung.shealth.vitality.nap_data", "score_after"): _registry(
        "Energy score after nap", unit="score"
    ),
    ("com.samsung.health.antioxidant", "level"): _registry(
        "Antioxidant level", enum={0: "very_low", 1: "low", 2: "adequate"}
    ),
    ("com.samsung.health.antioxidant", "antioxidant"): _registry(
        "Measured antioxidant score", unit="score"
    ),
    ("com.samsung.shealth.activity_level", "activity_level"): _registry(
        "Activity level",
        enum=cast(
            "CategoryScale", CATEGORY_SCALES["com.samsung.shealth.activity_level", "activity_level"]
        ).labels,
    ),
    ("com.samsung.shealth.exercise.hr_zone", "max_hr_custom"): _registry(
        "Custom maximum heart-rate threshold"
    ),
    ("com.samsung.shealth.exercise.hr_zone", "max_hr_auto"): _registry(
        "Watch-updated maximum heart-rate threshold"
    ),
    ("com.samsung.shealth.exercise.hr_zone", "at"): _registry("Automatically updated AT value"),
    ("com.samsung.shealth.exercise.hr_zone", "ant"): _registry("Automatically updated ANT value"),
    # Sleep: the official legacy API documents these exact temporal fields.
    ("com.samsung.health.sleep", "start_time"): _official(
        "UTC measurement start (user goes to bed)", SLEEP, unit="ms_since_epoch"
    ),
    ("com.samsung.health.sleep", "end_time"): _official(
        "UTC measurement end (user wakes up)", SLEEP, unit="ms_since_epoch"
    ),
    ("com.samsung.health.sleep", "time_offset"): _official(
        "Time-zone and daylight-saving offset", SESSION, unit="ms"
    ),
    ("com.samsung.health.sleep", "efficiency"): _apk(
        "Samsung Health sleep efficiency used as a percentage in actual-sleep-time calculation",
        f"{APK_SLEEP_ITEM}#L211-L213",
        unit="percent",
    ),
    ("com.samsung.health.sleep", "sleep_duration"): _apk(
        "Sleep-duration score factor converted from minutes to milliseconds by the app",
        f"{APK_SLEEP_ITEM}#L315-L333",
        unit="min",
    ),
    ("com.samsung.health.sleep", "movement_awakening"): _apk(
        "Movement-awakenings sleep score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "physical_recovery"): _apk(
        "Physical-recovery sleep score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "mental_recovery"): _apk(
        "Mental-recovery sleep score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "sleep_cycle"): _apk(
        "Sleep-cycle count score factor", APK_SCORE_MAPPING, unit="count"
    ),
    ("com.samsung.health.sleep", "factor_01"): _apk(
        "First-cycle deep-sleep score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "factor_02"): _apk(
        "Total deep-sleep score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "factor_03"): _apk(
        "First-cycle awake score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "factor_04"): _apk("Awake-in-REM score factor", APK_SCORE_MAPPING),
    ("com.samsung.health.sleep", "factor_05"): _apk("Total-awake score factor", APK_SCORE_MAPPING),
    ("com.samsung.health.sleep", "factor_06"): _apk("Sleep-time score factor", APK_SCORE_MAPPING),
    ("com.samsung.health.sleep", "factor_07"): _apk(
        "First-cycle-duration score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "factor_08"): _apk(
        "Wake-after-sleep-onset-in-REM score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "factor_09"): _apk(
        "Total wake-after-sleep-onset score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "factor_10"): _apk(
        "Sleep-latency score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "total_rem_duration"): _apk(
        "Total REM-duration score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "total_light_duration"): _apk(
        "Total light-sleep-duration score factor", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "deep_score"): _apk(
        "Deep-sleep component score", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "rem_score"): _apk("REM component score", APK_SCORE_MAPPING),
    ("com.samsung.health.sleep", "wake_score"): _apk(
        "Awake/restfulness component score", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "latency_score"): _apk(
        "Sleep-latency component score", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "total_sleep_time_score"): _apk(
        "Total-sleep-time component score", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "deep_weight"): _apk("Deep-sleep score weight", APK_SCORE_MAPPING),
    ("com.samsung.health.sleep", "rem_weight"): _apk("REM score weight", APK_SCORE_MAPPING),
    ("com.samsung.health.sleep", "wake_weight"): _apk(
        "Awake/restfulness score weight", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "latency_weight"): _apk(
        "Sleep-latency score weight", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "total_sleep_time_weight"): _apk(
        "Total-sleep-time score weight", APK_SCORE_MAPPING
    ),
    ("com.samsung.health.sleep", "sleep_efficiency_with_latency"): _apk(
        "Sleep-efficiency-with-latency score factor", APK_SCORE_MAPPING
    ),
    # Sleep stages and their official numeric constants.
    ("com.samsung.health.sleep_stage", "start_time"): _official(
        "UTC sleep-stage interval start", SLEEP_STAGE, unit="ms_since_epoch"
    ),
    ("com.samsung.health.sleep_stage", "end_time"): _official(
        "UTC sleep-stage interval end", SLEEP_STAGE, unit="ms_since_epoch"
    ),
    ("com.samsung.health.sleep_stage", "time_offset"): _official(
        "Time-zone and daylight-saving offset", SLEEP_STAGE, unit="ms"
    ),
    ("com.samsung.health.sleep_stage", "sleep_id"): _official(
        "Identifier of the parent sleep record", SLEEP_STAGE
    ),
    ("com.samsung.health.sleep_stage", "stage"): _official(
        "Sleep stage assigned to this interval",
        SLEEP_STAGE,
        enum={40001: "awake", 40002: "light", 40003: "deep", 40004: "rem"},
    ),
    # Daily steps. SOURCE_TYPE_ALL (-2) is Samsung's deduplicated all-source total.
    ("com.samsung.shealth.step_daily_trend", "day_time"): _official(
        "UTC midnight of the summarized day", STEPS, unit="ms_since_epoch"
    ),
    ("com.samsung.shealth.step_daily_trend", "count"): _official(
        "Total daily step count", STEPS, unit="step"
    ),
    ("com.samsung.shealth.step_daily_trend", "distance"): _official(
        "Total distance for daily steps", STEPS, unit="m"
    ),
    ("com.samsung.shealth.step_daily_trend", "calorie"): _official(
        "Total calories burned for daily steps", STEPS, unit="kcal"
    ),
    ("com.samsung.shealth.step_daily_trend", "speed"): _official(
        "Average speed of daily steps", STEPS, unit="m/s"
    ),
    ("com.samsung.shealth.step_daily_trend", "source_pkg_name"): _official(
        "Package providing the step data", STEPS
    ),
    ("com.samsung.shealth.step_daily_trend", "source_type"): _official(
        "Kind of step-data source",
        STEPS,
        enum={-2: "all_sources_deduplicated", -1: "partner_app", 0: "phone_only"},
        enum_exhaustive=False,
    ),
    ("com.samsung.shealth.step_daily_trend", "binning_data"): _official(
        "ZIP-compressed JSON with 10-minute step bins", STEPS
    ),
    # Heart rate.
    ("com.samsung.health.heart_rate", "start_time"): _official(
        "UTC measurement start", HEART_RATE, unit="ms_since_epoch"
    ),
    ("com.samsung.health.heart_rate", "end_time"): _official(
        "UTC measurement end", HEART_RATE, unit="ms_since_epoch"
    ),
    ("com.samsung.health.heart_rate", "heart_rate"): _official(
        "Heart-rate value", HEART_RATE, unit="bpm", valid_range=(0.0, 300.0)
    ),
    ("com.samsung.health.heart_rate", "heart_beat_count"): _official(
        "Total heartbeat count during measurement",
        HEART_RATE,
        unit="beat",
        valid_range=(0.0, None),
    ),
    ("com.samsung.health.heart_rate", "min"): _official(
        "Minimum value represented in binning_data",
        HEART_RATE,
        unit="bpm",
        valid_range=(0.0, 300.0),
    ),
    ("com.samsung.health.heart_rate", "max"): _official(
        "Maximum value represented in binning_data",
        HEART_RATE,
        unit="bpm",
        valid_range=(0.0, 300.0),
    ),
    ("com.samsung.health.heart_rate", "binning_data"): _official(
        "Binned heart-rate measurement payload", HEART_RATE
    ),
    ("com.samsung.health.heart_rate", "comment"): _official(
        "Comment for the measurement", HEART_RATE, max_length=255
    ),
    ("com.samsung.health.heart_rate", "tag_id"): {
        "meaning": "Heart rate measurement category. Filter tag_id for the daily resting heart rate and read heart_rate in bpm.",
        "enum": {
            21301: "Resting",
            21311: "Automatic resting",
            21313: "Continuous",
            21316: "Daily resting",
        },
        "enum_exhaustive": False,
        "provenance": {
            "status": "apk_decompiled",
            "source": "Samsung Health HeartRateTag, corroborated by cloud records in SHMCP-20",
            "apk_version": "7.1.4.003",
        },
    },
    # Oxygen saturation. Only fields explicitly covered by Samsung are marked.
    ("com.samsung.health.oxygen_saturation", "start_time"): _official(
        "UTC measurement start", OXYGEN, unit="ms_since_epoch"
    ),
    ("com.samsung.health.oxygen_saturation", "end_time"): _official(
        "UTC measurement end", OXYGEN, unit="ms_since_epoch"
    ),
    ("com.samsung.health.oxygen_saturation", "spo2"): _official(
        "Oxygen saturation value", OXYGEN, unit="percent", valid_range=(0.0, 100.0)
    ),
    ("com.samsung.health.oxygen_saturation", "heart_rate"): _official(
        "Heart-rate value associated with the measurement",
        OXYGEN,
        unit="bpm",
        valid_range=(0.0, 300.0),
    ),
    ("com.samsung.health.oxygen_saturation", "comment"): _official(
        "Comment for the measurement", OXYGEN, max_length=255
    ),
    # Exercise core measures.
    ("com.samsung.health.exercise", "start_time"): _official(
        "UTC exercise start", EXERCISE, unit="ms_since_epoch"
    ),
    ("com.samsung.health.exercise", "end_time"): _official(
        "UTC exercise end", EXERCISE, unit="ms_since_epoch"
    ),
    ("com.samsung.health.exercise", "duration"): _official(
        "Exercise duration", EXERCISE, unit="ms"
    ),
    ("com.samsung.health.exercise", "distance"): _official(
        "Distance covered during exercise", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "calorie"): _official(
        "Calories burned during exercise", EXERCISE, unit="kcal"
    ),
    ("com.samsung.health.exercise", "mean_heart_rate"): _official(
        "Mean heart rate", EXERCISE, unit="bpm", valid_range=(0.0, 300.0)
    ),
    ("com.samsung.health.exercise", "min_heart_rate"): _official(
        "Minimum heart rate", EXERCISE, unit="bpm", valid_range=(0.0, 300.0)
    ),
    ("com.samsung.health.exercise", "max_heart_rate"): _official(
        "Maximum heart rate", EXERCISE, unit="bpm", valid_range=(0.0, 300.0)
    ),
    ("com.samsung.health.exercise", "altitude_gain"): _official(
        "Increased altitude during activity", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "altitude_loss"): _official(
        "Decreased altitude during activity", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "incline_distance"): _official(
        "Uphill distance during activity", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "decline_distance"): _official(
        "Downhill distance during activity", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "mean_cadence"): _official(
        "Mean cadence rate per minute. For running, each footfall counts as one step.",
        EXERCISE,
        unit="count/min",
    ),
    ("com.samsung.health.exercise", "max_cadence"): _official(
        "Maximum cadence rate per minute. For running, each footfall counts as one step.",
        EXERCISE,
        unit="count/min",
    ),
    ("com.samsung.health.exercise", "live_data.cadence"): _official(
        "Cadence rate per minute at the segment. For running, each footfall counts as one step.",
        EXERCISE,
        unit="count/min",
    ),
    ("com.samsung.health.exercise", "exercise_type"): _official(
        "Predefined exercise type", EXERCISE
    ),
    ("com.samsung.health.exercise", "count"): _official(
        "Count of a repetitive action", EXERCISE, unit="count"
    ),
    ("com.samsung.health.exercise", "count_type"): _official(
        "Type of repetitive-action count", EXERCISE
    ),
    ("com.samsung.health.exercise", "max_speed"): _official("Maximum speed", EXERCISE, unit="m/s"),
    ("com.samsung.health.exercise", "mean_speed"): _official("Mean speed", EXERCISE, unit="m/s"),
    ("com.samsung.health.exercise", "max_altitude"): _official(
        "Maximum altitude", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "min_altitude"): _official(
        "Minimum altitude", EXERCISE, unit="m"
    ),
    ("com.samsung.health.exercise", "max_power"): _official("Maximum power", EXERCISE, unit="W"),
    ("com.samsung.health.exercise", "mean_power"): _official("Mean power", EXERCISE, unit="W"),
    ("com.samsung.health.exercise", "max_rpm"): _official(
        "Maximum revolutions per minute", EXERCISE, unit="rpm"
    ),
    ("com.samsung.health.exercise", "mean_rpm"): _official(
        "Mean revolutions per minute", EXERCISE, unit="rpm"
    ),
    ("com.samsung.health.exercise", "live_data"): _official(
        "Compressed JSON live measurements recorded during exercise", EXERCISE
    ),
    ("com.samsung.health.exercise", "location_data"): _official(
        "Compressed JSON trajectory data recorded during exercise", EXERCISE
    ),
    ("com.samsung.health.exercise", "vo2_max"): _official(
        "Maximal oxygen consumption during exercise", EXERCISE
    ),
    ("com.samsung.health.exercise", "comment"): _official(
        "Comment attached to the exercise", EXERCISE, max_length=255
    ),
    ("com.samsung.health.exercise", "additional"): _official(
        "Additional exercise detail payload", EXERCISE
    ),
    # Weight and body composition.
    ("com.samsung.health.weight", "start_time"): _official(
        "UTC measurement time", WEIGHT, unit="ms_since_epoch"
    ),
    ("com.samsung.health.weight", "time_offset"): _official(
        "Time-zone and daylight-saving offset", WEIGHT, unit="ms"
    ),
    ("com.samsung.health.weight", "weight"): _official(
        "Measured weight", WEIGHT, unit="kg", valid_range=(2.0, 500.0)
    ),
    ("com.samsung.health.weight", "height"): _official(
        "Height", WEIGHT, unit="cm", valid_range=(20.0, 300.0)
    ),
    ("com.samsung.health.weight", "body_fat"): _official(
        "Body-fat ratio", WEIGHT, unit="percent", valid_range=(1.0, 75.0)
    ),
    ("com.samsung.health.weight", "body_fat_mass"): _official(
        "Body-fat mass", WEIGHT, unit="kg", valid_range=(2.0, 500.0)
    ),
    ("com.samsung.health.weight", "muscle_mass"): _official(
        "Muscle-mass ratio", WEIGHT, unit="percent", valid_range=(10.0, 99.0)
    ),
    ("com.samsung.health.weight", "fat_free"): _official(
        "Fat-free ratio", WEIGHT, unit="percent", valid_range=(0.0, 100.0)
    ),
    ("com.samsung.health.weight", "fat_free_mass"): _official(
        "Fat-free mass", WEIGHT, unit="kg", valid_range=(2.0, 500.0)
    ),
    ("com.samsung.health.weight", "skeletal_muscle"): _official(
        "Skeletal-muscle ratio", WEIGHT, unit="percent", valid_range=(5.0, 90.0)
    ),
    ("com.samsung.health.weight", "skeletal_muscle_mass"): _official(
        "Skeletal-muscle mass", WEIGHT, unit="kg", valid_range=(2.0, 500.0)
    ),
    ("com.samsung.health.weight", "total_body_water"): _official(
        "Total body water", WEIGHT, unit="L", valid_range=(2.0, 500.0)
    ),
    ("com.samsung.health.weight", "basal_metabolic_rate"): _official(
        "Basal metabolic rate", WEIGHT, unit="kcal/day", valid_range=(100.0, 10_000.0)
    ),
    ("com.samsung.health.weight", "comment"): _official(
        "Comment for the measurement", WEIGHT, max_length=255
    ),
}


# Samsung documents these names in its Common/Discrete/Session contracts.
# Private Cloud manifests reuse them, but unpublished inheritance is not assumed;
# they therefore use the separate official_schema_convention status.
COMMON_SEMANTICS: dict[str, FieldSemantics] = {
    "datauuid": _convention("Unique record identifier", COMMON),
    "create_time": _convention("UTC record creation time", COMMON, unit="ms_since_epoch"),
    "update_time": _convention("UTC record last-update time", COMMON, unit="ms_since_epoch"),
    "pkg_name": _convention("Package that supplied the record", COMMON),
    "deviceuuid": _convention("Device identifier associated with the record", COMMON),
    "start_time": _convention("UTC measurement start time", SESSION, unit="ms_since_epoch"),
    "end_time": _convention("UTC measurement end time", SESSION, unit="ms_since_epoch"),
    "time_offset": _convention("Time-zone and daylight-saving offset", SESSION, unit="ms"),
}


def field_semantics(manifest_id: str, field: str) -> FieldSemantics | None:
    """Return an independently reviewable exact-match semantic definition."""
    definition = SEMANTICS.get((manifest_id, field)) or COMMON_SEMANTICS.get(field)
    return definition.copy() if definition is not None else None

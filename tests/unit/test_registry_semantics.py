import pytest

from samsung_health_cloud.metric_definitions import Registry, field_selection_policy
from samsung_health_cloud.metric_discovery import field_detail
from samsung_health_cloud.semantics import field_semantics


@pytest.mark.parametrize(
    ("manifest", "field", "unit"),
    [
        ("com.samsung.health.caffeine_intake", "amount", "mg"),
        ("com.samsung.health.caffeine_intake", "unit_amount", "mg"),
        ("com.samsung.health.water_intake", "amount", "mL"),
        ("com.samsung.health.water_intake", "unit_amount", "mL"),
        ("com.samsung.shealth.vitality.nap_data", "score_before", "score"),
        ("com.samsung.shealth.vitality.nap_data", "score_after", "score"),
        ("com.samsung.health.antioxidant", "antioxidant", "score"),
        ("com.samsung.health.nutrition", "total_fat", "g"),
        ("com.samsung.shealth.vitality_score", "total_score", "score"),
        ("com.samsung.shealth.sleep_combined", "sleep_duration", "min"),
        ("com.samsung.shealth.sleep_combined", "total_rem_duration", "min"),
        ("com.samsung.shealth.sleep_combined", "total_light_duration", "min"),
    ],
)
def test_registry_units_are_exact_and_selectable(manifest: str, field: str, unit: str):
    semantic = field_semantics(manifest, field)
    assert semantic is not None
    assert "unit" in semantic and semantic["unit"] == unit
    assert semantic["provenance"]["status"] == "samsung_manifest_registry"
    assert field_selection_policy(manifest, field, {}) == "declared"
    assert field_semantics("other.manifest", field) is None


def test_antioxidant_level_is_an_enum_without_a_unit():
    semantic = field_semantics("com.samsung.health.antioxidant", "level")
    assert semantic is not None
    assert semantic.get("enum") == {0: "very_low", 1: "low", 2: "adequate"}
    assert semantic.get("enum_exhaustive") is True
    assert "unit" not in semantic
    registry: Registry = {
        "com.samsung.health.antioxidant": {"fields": [{"path": ["level"], "type": "int"}]}
    }
    detail = field_detail(
        registry,
        "com.samsung.health.antioxidant",
        "level",
        False,
        False,
        True,
        True,
        False,
    )
    assert detail["unit"] is None and detail["unit_status"] == "not_applicable"


def test_activity_level_is_an_enum_without_a_unit():
    semantic = field_semantics("com.samsung.shealth.activity_level", "activity_level")
    assert semantic is not None
    assert semantic.get("enum") == {
        180002: "sedentary",
        180003: "low active",
        180004: "active",
        180005: "very active",
    }
    assert "unit" not in semantic


@pytest.mark.parametrize("field", ["max_hr_custom", "max_hr_auto", "at", "ant"])
def test_hr_zone_values_have_no_assumed_unit(field: str):
    semantic = field_semantics("com.samsung.shealth.exercise.hr_zone", field)
    assert semantic is not None
    assert semantic["provenance"]["status"] == "samsung_manifest_registry"
    assert "unit" not in semantic

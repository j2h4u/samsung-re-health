import base64
import gzip
import json
from datetime import date
from typing import cast

import pytest

from samsung_health_cloud.metric_forms import (
    DAILY,
    DESCRIBED_FORMS,
    EXERCISE,
    HEART_HEALTH_SCORE,
    HRV,
    RECOVERY_HEART_RATE,
    STRESS,
    MetricForm,
    UnreadableMeasurementPayload,
    iter_measurements,
    metric_form,
)


def packed(value: object) -> str:
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def required_form(manifest: str, field: str) -> MetricForm:
    form = metric_form(manifest, field)
    assert form is not None
    return form


def member(value: object, key: str) -> object:
    assert isinstance(value, dict)
    return cast("dict[object, object]", value)[key]


def test_scalar_and_timed_series():
    t = 1700000000000
    assert list(
        iter_measurements({"start_time": t, "weight": 70}, required_form("weight", "weight"))
    ) == [(t, 70)]
    record = {
        "binning_data": packed(
            [
                {"start_time": t, "score": 12},
                {"start_time": t + 1, "score": 20},
                {"start_time": 4, "score": 99},
            ]
        )
    }
    assert list(iter_measurements(record, required_form(STRESS, "binning_data.score"))) == [
        (t, 12),
        (t + 1, 20),
    ]
    assert list(
        iter_measurements(
            {"binning_data": packed([{"start_time": t, "rmssd": 13.5}])},
            required_form(HRV, "binning_data.rmssd"),
        )
    ) == [(t, 13.5)]
    assert list(
        iter_measurements(
            {"live_data": packed([{"start_time": t, "heart_rate": 110}])},
            required_form(EXERCISE, "live_data.heart_rate"),
        )
    ) == [(t, 110)]
    assert metric_form(EXERCISE, "live_data.unknown") is None


def test_recovery_heart_rate_and_descriptive_only_forms():
    t = 1700000000000
    form = required_form(RECOVERY_HEART_RATE, "heart_rate.chart_data.heart_rate")
    assert form.unit == "bpm"
    assert list(
        iter_measurements(
            {
                "heart_rate": packed(
                    {
                        "chart_data": [
                            {"start_time": t, "elapsed_time": 12, "heart_rate": 110},
                            {"start_time": 12, "elapsed_time": 12, "heart_rate": 100},
                        ]
                    }
                )
            },
            form,
        )
    ) == [(t, 110)]
    assert list(iter_measurements({"heart_rate": packed({"chart_data": []})}, form)) == []
    assert list(iter_measurements({"heart_rate": packed({"is_valid": False})}, form)) == []
    assert list(iter_measurements({}, form)) == []
    for invalid in ([], {}, {"is_valid": True}, {"is_valid": False, "chart_data": {}}, "bad"):
        with pytest.raises(UnreadableMeasurementPayload):
            list(iter_measurements({"heart_rate": packed(invalid)}, form))
    for manifest, field in DESCRIBED_FORMS:
        assert metric_form(manifest, field) is None


@pytest.mark.parametrize(
    "manifest,source,field,time_field,value",
    [
        (
            "com.samsung.health.advanced_glycation_endproduct.raw",
            "binning_data",
            "score",
            "timestamp",
            7.2,
        ),
        ("com.samsung.health.floors_climbed", "raw_data", "floor", "end_time", 3),
    ],
)
def test_verified_point_time_fields(
    manifest: str, source: str, field: str, time_field: str, value: int | float
):
    t = 1700000000000
    form = required_form(manifest, f"{source}.{field}")
    record = {source: packed([{time_field: t, field: value, "start_time": 4}])}
    assert list(iter_measurements(record, form)) == [(t, value)]


def test_exercise_location_projections_exclude_coordinates():
    t = 1700000000000
    record = {
        "location_data": packed(
            [
                {
                    "start_time": t,
                    "altitude": 123.5,
                    "accuracy": 4.2,
                    "latitude": 1.0,
                    "longitude": 2.0,
                },
                {"start_time": t + 1, "altitude": 124.0, "latitude": 1.1, "longitude": 2.1},
            ]
        )
    }
    for field, expected in (
        ("altitude", [(t, 123.5), (t + 1, 124.0)]),
        ("accuracy", [(t, 4.2)]),
    ):
        form = required_form(EXERCISE, f"location_data.{field}")
        assert form.shape == "points"
        assert form.time_field == "start_time"
        assert form.unit is None
        assert list(iter_measurements(record, form)) == expected
    for field in ("latitude", "longitude", "unknown"):
        assert metric_form(EXERCISE, f"location_data.{field}") is None


def test_summary_does_not_assign_dates_to_chart_points():
    t = 1700000000000
    record = {
        "start_time": t,
        "additional_internal": packed(
            {
                "data": [
                    {
                        "service_name": "Myotest",
                        "advanced_metrics": [
                            {
                                "data_type": "asymmetry",
                                "overall_score": 42,
                                "chart_data": [{"duration": 5, "value": 1}],
                            }
                        ],
                    }
                ]
            }
        ),
    }
    form = required_form(EXERCISE, "additional_internal.Myotest.asymmetry.overall_score")
    assert list(iter_measurements(record, form)) == [(t, 42)]
    assert metric_form(EXERCISE, "additional_internal.Myotest.asymmetry.chart_data.value") is None
    with pytest.raises(UnreadableMeasurementPayload):
        list(
            iter_measurements({"binning_data": "bad"}, required_form(STRESS, "binning_data.score"))
        )
    assert list(iter_measurements({}, form)) == []
    assert list(iter_measurements({"additional_internal": packed({"data": []})}, form)) == []
    with pytest.raises(UnreadableMeasurementPayload):
        list(iter_measurements({"additional_internal": packed([])}, form))


def test_discovery_exposes_nested_forms_and_scalar_shapes():
    from samsung_health_cloud.metric_definitions import Registry
    from samsung_health_cloud.metric_discovery import field_detail, search

    schemas: Registry = {STRESS: {"fields": [{"path": ["binning_data"], "type": "string"}]}}
    matches = search(schemas, "available", "binning_data.score", (50, 0))["matches"]
    assert any(
        m.get("field") == "binning_data.score" and m.get("measurement_form") == "intervals"
        for m in matches
    )
    detail = field_detail(schemas, STRESS, "binning_data.score", (False, True, True, True, False))
    assert detail["measurement_form"] == {
        "shape": "intervals",
        "source": "binning_data",
        "field": "binning_data.score",
        "time_basis": "instant",
        "provenance": "observed_local_payload",
        "unit": "score",
    }
    assert member(detail["local"], "available") is None
    assert detail["grouped_analysis_supported"] is True
    detail = field_detail({}, "weight", "weight", (True, True, True, True, True))
    assert member(detail["measurement_form"], "shape") == "scalar"
    detail = field_detail(
        {}, "com.samsung.shealth.vitality_score", "total_score", (True, True, True, True, True)
    )
    assert member(detail["measurement_form"], "time_field") == "day_time"
    assert member(detail["measurement_form"], "time_basis") == "utc_midnight_date"


def test_daily_dates_validate_source_and_ages_accepts_non_midnight():
    daily = required_form("com.samsung.shealth.vitality_score", "total_score")
    ages = required_form("com.samsung.health.advanced_glycation_endproduct", "score")
    midnight = 1704067200000
    assert required_form(HEART_HEALTH_SCORE, "total_score").time_basis == "utc_midnight_date"
    for manifest in DAILY:
        assert list(
            iter_measurements({"day_time": midnight, "value": 1}, required_form(manifest, "value"))
        ) == [(date(2024, 1, 1), 1)]
    assert list(iter_measurements({"day_time": midnight, "total_score": 42}, daily)) == [
        (date(2024, 1, 1), 42)
    ]
    for value in (None, "1704067200000", midnight + 1, 10**30):
        assert list(iter_measurements({"day_time": value, "total_score": 42}, daily)) == []
    assert list(iter_measurements({"day_time": midnight + 9 * 3600000, "score": 7}, ages)) == [
        (date(2024, 1, 1), 7)
    ]

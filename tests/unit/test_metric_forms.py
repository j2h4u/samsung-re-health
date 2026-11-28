import base64
import gzip
import json
from datetime import date

from samsung_health_cloud.metric_forms import (
    DAILY,
    EXERCISE,
    HRV,
    STRESS,
    iter_measurements,
    metric_form,
)


def packed(value):
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def test_scalar_and_timed_series():
    t = 1700000000000
    assert list(
        iter_measurements({"start_time": t, "weight": 70}, metric_form("weight", "weight"))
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
    assert list(iter_measurements(record, metric_form(STRESS, "binning_data.score"))) == [
        (t, 12),
        (t + 1, 20),
    ]
    assert list(
        iter_measurements(
            {"binning_data": packed([{"start_time": t, "rmssd": 13.5}])},
            metric_form(HRV, "binning_data.rmssd"),
        )
    ) == [(t, 13.5)]
    assert list(
        iter_measurements(
            {"live_data": packed([{"start_time": t, "heart_rate": 110}])},
            metric_form(EXERCISE, "live_data.heart_rate"),
        )
    ) == [(t, 110)]
    assert metric_form(EXERCISE, "live_data.unknown") is None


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
    form = metric_form(EXERCISE, "additional_internal.Myotest.asymmetry.overall_score")
    assert list(iter_measurements(record, form)) == [(t, 42)]
    assert metric_form(EXERCISE, "additional_internal.Myotest.asymmetry.chart_data.value") is None
    assert (
        list(iter_measurements({"binning_data": "bad"}, metric_form(STRESS, "binning_data.score")))
        == []
    )


def test_discovery_exposes_nested_forms_and_scalar_shapes():
    from samsung_health_cloud.metric_discovery import field_detail, search

    schemas = {STRESS: {"fields": [{"path": ["binning_data"], "type": "string"}]}}
    matches = search(schemas, "available", "binning_data.score", 50, 0)["matches"]
    assert any(
        m["field"] == "binning_data.score" and m["measurement_form"] == "intervals" for m in matches
    )
    detail = field_detail(schemas, STRESS, "binning_data.score", False, True, True, True, False)
    assert detail["measurement_form"] == {
        "shape": "intervals",
        "source": "binning_data",
        "field": "binning_data.score",
        "time_basis": "instant",
    }
    assert detail["local"]["available"] is None
    assert detail["grouped_analysis_supported"] is True
    detail = field_detail({}, "weight", "weight", True, True, True, True, True)
    assert detail["measurement_form"]["shape"] == "scalar"
    detail = field_detail(
        {}, "com.samsung.shealth.vitality_score", "total_score", True, True, True, True, True
    )
    assert detail["measurement_form"]["time_field"] == "day_time"
    assert detail["measurement_form"]["time_basis"] == "utc_midnight_date"


def test_daily_dates_validate_source_and_ages_accepts_non_midnight():
    daily = metric_form("com.samsung.shealth.vitality_score", "total_score")
    ages = metric_form("com.samsung.health.advanced_glycation_endproduct", "score")
    midnight = 1704067200000
    assert len(DAILY) == 6
    for manifest in DAILY:
        assert list(
            iter_measurements({"day_time": midnight, "value": 1}, metric_form(manifest, "value"))
        ) == [(date(2024, 1, 1), 1)]
    assert list(iter_measurements({"day_time": midnight, "total_score": 42}, daily)) == [
        (date(2024, 1, 1), 42)
    ]
    for value in (None, "1704067200000", midnight + 1, 10**30):
        assert list(iter_measurements({"day_time": value, "total_score": 42}, daily)) == []
    assert list(iter_measurements({"day_time": midnight + 9 * 3600000, "score": 7}, ages)) == [
        (date(2024, 1, 1), 7)
    ]

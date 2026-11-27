import base64
import gzip
import json

from samsung_health_cloud.metric_forms import EXERCISE, HRV, STRESS, iter_measurements, metric_form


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
    }
    assert detail["local"]["available"] is None
    assert detail["grouped_analysis_supported"] is True
    detail = field_detail({}, "weight", "weight", True, True, True, True, True)
    assert detail["measurement_form"]["shape"] == "scalar"

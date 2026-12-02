import base64
import gzip
import json

import pytest

from samsung_health_cloud.metric_forms import UnreadableMeasurementPayload
from samsung_health_cloud.relative_rows import RELATIVE_TABLES, relative_rows


def packed(value: object) -> str:
    return base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()


def test_stress_calibration_bins_preserve_order_and_stored_anchor():
    record = {
        "histogram": packed({"values": [3, 1], "pwa": [7], "version": 2}),
        "base_hr": 60,
        "decay_time": 30,
    }
    assert list(relative_rows("stress_calibration_bins", record)) == [
        ("values", 0, 3, 2, 60, 30),
        ("values", 1, 1, 2, 60, 30),
        ("pwa", 0, 7, 2, 60, 30),
    ]
    table = RELATIVE_TABLES[("com.samsung.shealth.stress.histogram", "stress_calibration_bins")]
    assert (table.anchor_source, table.anchor_label) == ("create_time", "saved_at_ms")
    record["histogram"] = packed({"values": [3], "version": 2})
    assert list(relative_rows("stress_calibration_bins", record)) == [("values", 0, 3, 2, 60, 30)]
    assert list(relative_rows("stress_calibration_bins", {})) == []
    for payload in (
        {"values": [True], "version": 2},
        {"values": [], "version": None},
        {"values": [], "version": 2, "pwa": None},
    ):
        record["histogram"] = packed(payload)
        with pytest.raises(UnreadableMeasurementPayload):
            list(relative_rows("stress_calibration_bins", record))


def test_ecg_samples_preserve_values_and_relative_offsets():
    record = {
        "chart_data": packed({"chart_values": [10, -2.5, 3]}),
        "sample_frequency": 500,
        "sample_count": 3,
        "start_time": 1000,
        "end_time": 1006,
    }
    assert list(relative_rows("ecg_samples", record)) == [
        (0, 10, 500, 0),
        (1, -2.5, 500, 2),
        (2, 3, 500, 4),
    ]
    assert list(relative_rows("ecg_samples", {})) == []
    for payload, frequency in (
        ({}, 500),
        ({"chart_values": [True]}, 500),
    ):
        with pytest.raises(UnreadableMeasurementPayload):
            list(
                relative_rows(
                    "ecg_samples", {"chart_data": packed(payload), "sample_frequency": frequency}
                )
            )


def test_ecg_mismatch_preserves_samples_without_offsets():
    record = {
        "chart_data": packed({"chart_values": [10, 20]}),
        "sample_frequency": 500,
        "sample_count": 3,
        "start_time": 1000,
        "end_time": 1004,
    }
    assert list(relative_rows("ecg_samples", record)) == [(0, 10, 500, None), (1, 20, 500, None)]
    record["sample_count"] = 2
    record["end_time"] = 1010
    assert list(relative_rows("ecg_samples", record)) == [(0, 10, 500, None), (1, 20, 500, None)]
    record["sample_frequency"] = 0
    assert list(relative_rows("ecg_samples", record)) == [(0, 10, None, None), (1, 20, None, None)]


def test_exercise_points_keep_service_and_series_order():
    record = {
        "additional_internal": packed(
            {
                "data": [
                    {"service_name": "Other"},
                    {
                        "service_name": "Myotest",
                        "advanced_metrics": [
                            {"data_type": "unknown", "chart_data": []},
                            {
                                "data_type": "asymmetry",
                                "chart_data": [
                                    {"duration": 15, "value": 1.5, "score": 4},
                                    {"duration": 20, "value": 2.5},
                                ],
                            },
                        ],
                    },
                    {
                        "service_name": "Laps",
                        "intervals": [
                            {"interval": 7, "interval_group": 2, "interval_type": 1},
                        ],
                    },
                ]
            }
        )
    }
    assert list(relative_rows("running_dynamics_points", record)) == [
        (1, 1, "asymmetry", 0, 15, 1.5, 4, None, None, None, None, "unknown"),
        (1, 1, "asymmetry", 1, 20, 2.5, None, None, None, None, None, "missing"),
    ]
    assert list(relative_rows("exercise_laps", record)) == [(2, 0, 7, 2, 1)]


@pytest.mark.parametrize(
    "name,payload",
    [
        ("exercise_laps", {"data": [{"service_name": "Laps", "intervals": [{"interval": 1}]}]}),
        (
            "running_dynamics_points",
            {
                "data": [
                    {
                        "service_name": "Myotest",
                        "advanced_metrics": [
                            {
                                "data_type": "stiffness",
                                "chart_data": [{"duration": 1, "value": "bad"}],
                            }
                        ],
                    }
                ]
            },
        ),
        ("exercise_laps", {"data": {}}),
    ],
)
def test_malformed_exercise_payload_raises(name: str, payload: object) -> None:
    with pytest.raises(UnreadableMeasurementPayload):
        list(relative_rows(name, {"additional_internal": packed(payload)}))

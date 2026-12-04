import base64
import gzip
import json

from samsung_health_cloud.record_output import redact_raw_records


def _encoded(payload: bytes) -> str:
    return base64.b64encode(gzip.compress(payload)).decode("ascii")


def test_hrv_output_accepts_valid_intervals_and_rejects_oversized_payload() -> None:
    intervals = [{"start_time": 1, "end_time": 2, "rmssd": 12.5, "sdnn": 8}]
    records: list[dict[str, object]] = [
        {"binning_data": _encoded(json.dumps(intervals).encode())},
        {"binning_data": _encoded(b" " * (32 * 1024 + 1))},
        {"binning_data": "not base64"},
    ]
    result = redact_raw_records(records, hrv=True)
    assert result[0] == {"binning_data": "[REDACTED]", "hrv_intervals": intervals}
    assert result[1]["hrv_intervals"] is None
    assert result[2]["hrv_intervals"] is None

"""Measurement forms and pure projections from cached records."""

import math
from dataclasses import dataclass

from .stored_payloads import decode_payload


@dataclass(frozen=True)
class MetricForm:
    field: str
    shape: str
    source: str
    value_key: str
    selector: str | None = None


STRESS = "com.samsung.shealth.stress"
HRV = "com.samsung.health.hrv"
EXERCISE = "com.samsung.health.exercise"

# These paths are supported by observed payload shapes, not inferred from names.
FORMS = {
    (manifest, f"{source}.{key}"): MetricForm(
        f"{source}.{key}", "points" if source == "live_data" else "intervals", source, key
    )
    for manifest, source, keys in (
        (STRESS, "binning_data", ("score", "score_min", "score_max")),
        (HRV, "binning_data", ("rmssd", "sdnn")),
        (
            "com.samsung.health.heart_rate",
            "binning_data",
            ("heart_rate", "heart_rate_min", "heart_rate_max"),
        ),
        ("com.samsung.health.oxygen_saturation", "binning", ("spo2", "spo2_min", "spo2_max")),
        ("com.samsung.health.skin_temperature", "binning_data", ("mean", "min", "max")),
        ("com.samsung.health.respiratory_rate", "binning_data", ("respiratory_rate",)),
        (
            EXERCISE,
            "live_data",
            ("percent_of_vo2max", "heart_rate", "speed", "distance", "cadence", "calorie"),
        ),
    )
    for key in keys
}
for _key in (
    "asymmetry",
    "effective_contact_time",
    "effective_flight_time",
    "regularity",
    "undulation",
    "stiffness",
):
    _field = f"additional_internal.Myotest.{_key}.overall_score"
    FORMS[(EXERCISE, _field)] = MetricForm(
        _field, "summary", "additional_internal", "overall_score", _key
    )


def metric_form(manifest_id: str, field: str) -> MetricForm | None:
    """Return a confirmed nested form, or a scalar form for a top-level field."""
    if (manifest_id, field) in FORMS:
        return FORMS[(manifest_id, field)]
    if "." not in field:
        return MetricForm(field, "scalar", field, field)
    return None


def _number(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _instant(value):
    # Health observations use absolute epoch milliseconds; offsets and indexes do not.
    return type(value) is int and 100_000_000_000 <= value < 2**63


def iter_measurements(record: dict, form: MetricForm):
    """Yield absolute measurement times and finite values in source order."""
    if form.shape == "scalar":
        time = record.get("start_time")
        value = record.get(form.value_key)
        if _instant(time) and _number(value):
            yield time, value
        return
    try:
        payload = decode_payload(record.get(form.source), recursive=form.shape == "summary")
    except ValueError:
        return
    if form.shape == "summary":
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            return
        for service in payload["data"]:
            if not isinstance(service, dict) or service.get("service_name") != "Myotest":
                continue
            metrics = service.get("advanced_metrics")
            if not isinstance(metrics, list):
                continue
            for metric in metrics:
                if isinstance(metric, dict) and metric.get("data_type") == form.selector:
                    value = metric.get(form.value_key)
                    time = record.get("start_time")
                    if _instant(time) and _number(value):
                        yield time, value
        return
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                time, value = item.get("start_time"), item.get(form.value_key)
                if _instant(time) and _number(value):
                    yield time, value

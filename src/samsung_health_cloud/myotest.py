"""Pure, atomic projection of Myotest chart points."""

from typing import NamedTuple

from .metric_forms import UnreadableMeasurementPayload, _number
from .samsung_field_dictionary import myotest_value_fields
from .stored_payloads import decode_payload


class MyotestPoint(NamedTuple):
    service_index: int
    series_index: int
    data_type: str
    point_index: int
    duration: int
    value: int | float
    score: int | float | None
    normalized_value: int | float | None
    value_unit: str | None


_LEGACY_TYPES = frozenset(
    (
        "asymmetry",
        "effective_contact_time",
        "effective_flight_time",
        "regularity",
        "undulation",
        "stiffness",
    )
)
_V2_INVALID_SCORE = 3


def _list(value):
    if not isinstance(value, list):
        raise UnreadableMeasurementPayload
    return value


def _sqlite_number(value):
    return _number(value) and (type(value) is not int or -(2**63) <= value < 2**63)


def project_myotest(source) -> list[MyotestPoint]:
    if source is None:
        return []
    try:
        payload = decode_payload(source)
    except ValueError as exc:
        raise UnreadableMeasurementPayload from exc
    if payload is None:
        return []
    if not isinstance(payload, dict):
        raise UnreadableMeasurementPayload
    definitions = myotest_value_fields()
    allowed = _LEGACY_TYPES | definitions.keys()
    seen = set()
    points = []
    for service_index, service in enumerate(_list(payload.get("data"))):
        if not isinstance(service, dict):
            raise UnreadableMeasurementPayload
        if service.get("service_name") != "Myotest":
            continue
        version = service.get("version")
        for series_index, series in enumerate(_list(service.get("advanced_metrics"))):
            if not isinstance(series, dict) or not isinstance(series.get("data_type"), str):
                raise UnreadableMeasurementPayload
            data_type = series["data_type"]
            if data_type not in allowed:
                continue
            if data_type in seen:
                raise UnreadableMeasurementPayload
            seen.add(data_type)
            definition = definitions.get(data_type)
            for point_index, point in enumerate(_list(series.get("chart_data"))):
                if not isinstance(point, dict):
                    raise UnreadableMeasurementPayload
                duration, value, score = (
                    point.get("duration"),
                    point.get("value"),
                    point.get("score"),
                )
                if (
                    type(duration) is not int
                    or not -(2**63) <= duration < 2**63
                    or not _sqlite_number(value)
                    or (score is not None and not _sqlite_number(score))
                ):
                    raise UnreadableMeasurementPayload
                normalized, unit = None, None
                if definition is not None and type(version) is int:
                    for rule in definition.conversions:
                        if (
                            version == rule.version
                            and not (version == 2 and score == _V2_INVALID_SCORE)
                            and value >= rule.minimum
                            and (rule.maximum is None or value <= rule.maximum)
                        ):
                            normalized = rule.transform(value) if rule.transform else value
                            unit = definition.unit
                            break
                points.append(
                    MyotestPoint(
                        service_index,
                        series_index,
                        data_type,
                        point_index,
                        duration,
                        value,
                        score,
                        normalized,
                        unit,
                    )
                )
    return points

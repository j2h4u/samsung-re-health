"""Pure, atomic projection of Myotest chart points."""

from collections.abc import Iterator
from typing import NamedTuple, TypeGuard, cast

from .measurement_values import is_measurement_number
from .metric_forms import EXERCISE, UnreadableMeasurementPayloadError, measurement_list
from .samsung_field_dictionary import (
    CATEGORY_SCALES,
    MYOTEST_OVERALL,
    MYOTEST_SCORE,
    CategoryScale,
    FieldDefinition,
    myotest_value_fields,
)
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
    source_version: int | None
    score_category: str | None
    score_status: str


class MyotestSeries(NamedTuple):
    service_index: int
    series_index: int
    data_type: str
    source_version: int | None
    overall_score: int | float | None
    overall_category: str | None
    overall_status: str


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


def _sqlite_number(value: object) -> TypeGuard[int | float]:
    return is_measurement_number(value) and (type(value) is not int or -(2**63) <= value < 2**63)


def project_myotest(source: object) -> list[MyotestPoint]:
    return project_myotest_workout(source)[0]


def project_myotest_workout(source: object) -> tuple[list[MyotestPoint], list[MyotestSeries]]:
    payload = _myotest_payload(source)
    if payload is None:
        return [], []
    definitions = myotest_value_fields()
    seen: set[str] = set()
    points: list[MyotestPoint] = []
    summaries: list[MyotestSeries] = []
    overall_scale = cast("CategoryScale", CATEGORY_SCALES[EXERCISE, MYOTEST_OVERALL])
    for service_index, service in enumerate(measurement_list(payload.get("data"))):
        if not isinstance(service, dict):
            raise UnreadableMeasurementPayloadError
        service = cast("dict[object, object]", service)
        if service.get("service_name") != "Myotest":
            continue
        version = service.get("version")
        source_version = version if _sqlite_number(version) and type(version) is int else None
        for series_index, data_type, series in _accepted_series(service, definitions, seen):
            definition = definitions.get(data_type)
            overall = series.get("overall_score")
            overall_category = overall_scale.decode(overall, version)
            summary = MyotestSeries(
                service_index,
                series_index,
                data_type,
                source_version,
                overall if _sqlite_number(overall) else None,
                *overall_category,
            )
            summaries.append(summary)
            points.extend(_series_points(series, summary, version, definition))
    return points, summaries


def _myotest_payload(source: object) -> dict[object, object] | None:
    if source is None:
        return None
    try:
        payload = decode_payload(source)
    except ValueError as exc:
        raise UnreadableMeasurementPayloadError from exc
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise UnreadableMeasurementPayloadError
    return cast("dict[object, object]", payload)


def _accepted_series(
    service: dict[object, object], definitions: dict[str, FieldDefinition], seen: set[str]
) -> Iterator[tuple[int, str, dict[object, object]]]:
    allowed = _LEGACY_TYPES | definitions.keys()
    for index, series in enumerate(measurement_list(service.get("advanced_metrics"))):
        if not isinstance(series, dict):
            raise UnreadableMeasurementPayloadError
        series = cast("dict[object, object]", series)
        data_type = series.get("data_type")
        if not isinstance(data_type, str):
            raise UnreadableMeasurementPayloadError
        if data_type not in allowed:
            continue
        if data_type in seen:
            raise UnreadableMeasurementPayloadError
        seen.add(data_type)
        yield index, data_type, series


def _series_points(
    series: dict[object, object],
    summary: MyotestSeries,
    version: object,
    definition: FieldDefinition | None,
) -> list[MyotestPoint]:
    points: list[MyotestPoint] = []
    point_scale = cast("CategoryScale", CATEGORY_SCALES[EXERCISE, MYOTEST_SCORE])
    for point_index, point in enumerate(measurement_list(series.get("chart_data"))):
        if not isinstance(point, dict):
            raise UnreadableMeasurementPayloadError
        point = cast("dict[object, object]", point)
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
            raise UnreadableMeasurementPayloadError
        category = point_scale.decode(score, version)
        normalized, unit = _normalize(value, version, category.status, definition)
        points.append(
            MyotestPoint(
                summary.service_index,
                summary.series_index,
                summary.data_type,
                point_index,
                duration,
                value,
                score,
                normalized,
                unit,
                summary.source_version,
                *category,
            )
        )
    return points


def _normalize(
    value: int | float, version: object, status: str, definition: FieldDefinition | None
) -> tuple[int | float | None, str | None]:
    if definition is not None and type(version) is int and status != "invalid":
        for rule in definition.conversions:
            if (
                version == rule.version
                and value >= rule.minimum
                and (rule.maximum is None or value <= rule.maximum)
            ):
                return rule.transform(value) if rule.transform else value, definition.unit
    return None, None

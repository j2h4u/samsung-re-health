import json
from dataclasses import replace
from typing import cast

import pytest

from samsung_health_cloud import myotest
from samsung_health_cloud.metric_forms import EXERCISE, UnreadableMeasurementPayload
from samsung_health_cloud.samsung_field_dictionary import (
    FIELD_DICTIONARY,
    myotest_field,
    myotest_field_path,
    myotest_value_fields,
)
from samsung_health_cloud.stored_payloads import MAX_INFLATED


def series(
    kind: str = "asymmetry", points: list[dict[str, object]] | None = None
) -> dict[str, object]:
    return {
        "data_type": kind,
        "chart_data": points
        if points is not None
        else [{"duration": 0, "value": -0.125, "score": 4}],
    }


def service(*rows: object, version: object = 2) -> dict[str, object]:
    return {"service_name": "Myotest", "version": version, "advanced_metrics": list(rows)}


def payload(*services: object) -> dict[str, object]:
    return {"data": list(services)}


def test_definitions_dynamic_and_shape_limited(monkeypatch: pytest.MonkeyPatch):
    fields = myotest_value_fields()
    asymmetry = fields["asymmetry"]
    assert asymmetry.source_versions == (2,)
    assert myotest_field(EXERCISE, myotest_field_path("asymmetry")) == asymmetry
    assert myotest_field("other", myotest_field_path("asymmetry")) is None
    monkeypatch.setitem(
        FIELD_DICTIONARY, (EXERCISE, myotest_field_path("third")), replace(asymmetry, title="Third")
    )
    monkeypatch.setitem(
        FIELD_DICTIONARY, (EXERCISE, "additional_internal.Myotest.bad.score"), asymmetry
    )
    monkeypatch.setitem(FIELD_DICTIONARY, ("other", myotest_field_path("outside")), asymmetry)
    assert "third" in myotest_value_fields()
    assert "outside" not in myotest_value_fields()
    assert myotest_field(EXERCISE, "additional_internal.Myotest.bad.score") is None
    assert myotest.project_myotest(payload(service(series("third"))))[0].normalized_value == -12.5


def test_values_versions_and_distinct_services():
    source = payload(
        service(series()),
        service(
            series(
                "effective_contact_time",
                [{"duration": 1, "value": 223}, {"duration": 2, "value": 0, "score": None}],
            )
        ),
    )
    rows = myotest.project_myotest(source)
    assert rows[0] == (0, 0, "asymmetry", 0, 0, -0.125, 4, -12.5, "%", 2, None, "unknown")
    assert [(p.normalized_value, p.value_unit) for p in rows[1:]] == [(223, "ms"), (0, "ms")]
    for version in (None, True, 2.0, "2", 3):
        point = myotest.project_myotest(payload(service(series(), version=version)))[0]
        assert (point.value, point.normalized_value, point.value_unit) == (-0.125, None, None)
    for kind, value in (
        ("asymmetry", 1.01),
        ("asymmetry", -1.01),
        ("effective_contact_time", -1),
        ("regularity", 3),
        ("regularity", -0.01),
        ("effective_flight_time", -1),
        ("undulation", -1),
        ("stiffness", -1),
    ):
        point = myotest.project_myotest(
            payload(service(series(kind, [{"duration": 0, "value": value}])))
        )[0]
        assert (point.normalized_value, point.value_unit) == (None, None)


def test_v2_invalid_score_preserves_raw_point_but_excludes_normalization():
    points = myotest.project_myotest(
        payload(
            service(
                series(
                    "regularity",
                    [
                        {"duration": 0, "value": 0, "score": 0},
                        {"duration": 1, "value": 0.5, "score": 3},
                    ],
                )
            )
        )
    )
    assert (points[0].value, points[0].score, points[0].normalized_value, points[0].value_unit) == (
        0,
        0,
        0,
        "1",
    )
    assert (points[1].value, points[1].score, points[1].normalized_value, points[1].value_unit) == (
        0.5,
        3,
        None,
        None,
    )


@pytest.mark.parametrize(
    "kind,value,expected,unit",
    [
        ("effective_flight_time", 123, 123, "ms"),
        ("regularity", 0, 0, "1"),
        ("regularity", 1, 1, "1"),
        ("regularity", 0.2, 0.2, "1"),
        ("undulation", 0.08, 8, "cm"),
        ("stiffness", 15000, 15, "kNm"),
    ],
)
def test_additional_v2_values(kind: str, value: float, expected: float, unit: str):
    point = myotest.project_myotest(
        payload(service(series(kind, [{"duration": 0, "value": value, "score": 4}])))
    )[0]
    assert (point.value, point.score, point.normalized_value, point.value_unit) == (
        value,
        4,
        expected,
        unit,
    )
    unsupported = myotest.project_myotest(
        payload(service(series(kind, [{"duration": 0, "value": value}]), version=3))
    )[0]
    assert (unsupported.normalized_value, unsupported.value_unit) == (None, None)


@pytest.mark.parametrize(
    "bad", [None, "1", True, {}, float("inf"), float("nan"), 2**63, -(2**63) - 1]
)
@pytest.mark.parametrize("field", ["duration", "value", "score"])
def test_bad_points(field: str, bad: object):
    if field == "score" and bad is None:
        return
    point: dict[str, object] = {"duration": 0, "value": 1, "score": 1}
    point[field] = bad
    with pytest.raises(UnreadableMeasurementPayload):
        myotest.project_myotest(payload(service(series(points=[point]))))


@pytest.mark.parametrize("field", ["duration", "value"])
def test_missing_required(field: str):
    point: dict[str, object] = {"duration": 0, "value": 1}
    del point[field]
    with pytest.raises(UnreadableMeasurementPayload):
        myotest.project_myotest(payload(service(series(points=[point]))))


def test_atomic_duplicates_and_invalid_tail():
    good = series()
    bad = series("regularity", [{"duration": 1, "value": "bad"}])
    for source in (
        payload(service(good, good)),
        payload(service(good), service(good, version=3)),
        payload(service(good, bad)),
    ):
        with pytest.raises(UnreadableMeasurementPayload):
            myotest.project_myotest(source)


def test_absence_unknown_and_bad_structure():
    assert myotest.project_myotest(None) == []
    assert myotest.project_myotest(payload()) == []
    assert (
        myotest.project_myotest(payload(service({"data_type": "unknown", "chart_data": "bad"})))
        == []
    )
    for source in (
        "{bad",
        [],
        {},
        {"data": None},
        payload(None),
        payload({"service_name": "Myotest", "advanced_metrics": None}),
        payload(service({"data_type": None})),
        payload(service(series(points=[]), {"data_type": "stiffness"})),
    ):
        with pytest.raises(UnreadableMeasurementPayload):
            myotest.project_myotest(source)


def test_one_decode_and_limits(monkeypatch: pytest.MonkeyPatch):
    calls = []
    decode = myotest.decode_payload

    def count(source: object) -> object:
        calls.append(source)
        return decode(source)

    monkeypatch.setattr(myotest, "decode_payload", count)
    assert len(myotest.project_myotest(json.dumps(payload(service(series()))))) == 1
    assert len(calls) == 1
    deep = payload(service(series()))
    services = cast(list[dict[str, object]], deep["data"])
    metrics = cast(list[dict[str, object]], services[0]["advanced_metrics"])
    tail = cast(list[dict[str, object]], metrics[0]["chart_data"])[0]
    tail["extra"] = [[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]
    for source in (deep, '{"data":[],"padding":"' + "x" * MAX_INFLATED + '"}'):
        with pytest.raises(UnreadableMeasurementPayload):
            myotest.project_myotest(source)


def test_exact_decode_limits():
    prefix = '{"data":[],"padding":"'
    suffix = '"}'
    exact = prefix + "x" * (MAX_INFLATED - len(prefix) - len(suffix)) + suffix
    assert myotest.project_myotest(exact) == []
    with pytest.raises(UnreadableMeasurementPayload):
        myotest.project_myotest(exact[:-2] + 'x"}')
    nested = 0
    for _ in range(31):
        nested = [nested]
    assert myotest.project_myotest({"data": [], "extra": nested}) == []
    with pytest.raises(UnreadableMeasurementPayload):
        myotest.project_myotest({"data": [], "extra": [nested]})

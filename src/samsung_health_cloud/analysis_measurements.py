"""Convert a source record into numeric and categorical observations."""

from collections.abc import Iterator
from datetime import date
from typing import TypedDict, Unpack

from .grouped_analysis import CategoryObservation
from .measurement_values import is_measurement_number
from .metric_forms import MetricForm, iter_measurements
from .metric_scales import resolve_ages
from .samsung_field_dictionary import AgesScale, CategoryScale, ScoreCategoryScale


class ObservationOptions(TypedDict):
    scope: str
    include_numeric: bool
    missing_value: object


def observations(
    record: dict[str, object],
    form: MetricForm,
    scale: AgesScale | CategoryScale | ScoreCategoryScale | None,
    **options: Unpack[ObservationOptions],
) -> Iterator[tuple[date | int, object]]:
    for instant, value in iter_measurements(record, form, include_unrated=scale is not None):
        if scale is not None:
            if isinstance(scale, AgesScale):
                label, _, status, _ = resolve_ages(record)
            else:
                label, status = scale.decode(value)
            yield instant, CategoryObservation(options["scope"], label, status)
        if (
            options["include_numeric"]
            and is_measurement_number(value)
            and value != options["missing_value"]
        ):
            yield instant, value

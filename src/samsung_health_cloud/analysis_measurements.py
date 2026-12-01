"""Convert a source record into numeric and categorical observations."""

from .grouped_analysis import CategoryObservation
from .measurement_values import is_measurement_number
from .metric_forms import iter_measurements
from .metric_scales import resolve_ages
from .samsung_field_dictionary import AgesScale


def observations(record, form, scale, scope, include_numeric, missing_value):
    for instant, value in iter_measurements(record, form, include_unrated=scale is not None):
        if scale is not None:
            if isinstance(scale, AgesScale):
                label, _, status, _ = resolve_ages(record)
            else:
                label, status = scale.decode(value)
            yield instant, CategoryObservation(scope, label, status)
        if include_numeric and is_measurement_number(value) and value != missing_value:
            yield instant, value

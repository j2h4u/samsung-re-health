"""Primitive validation for measurement values and absolute timestamps."""

import math
from typing import TypeGuard, cast

_MIN_EPOCH_MILLIS = 100_000_000_000


def numeric_field_values(rows: list[dict[str, object]], field: str) -> list[float]:
    return [
        float(cast(int | float, row[field]))
        for row in rows
        if isinstance(row.get(field), (int, float))
    ]


def is_measurement_number(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def is_epoch_millis(value: object) -> TypeGuard[int]:
    # Health observations use absolute epoch milliseconds; offsets and indexes do not.
    return type(value) is int and _MIN_EPOCH_MILLIS <= value < 2**63

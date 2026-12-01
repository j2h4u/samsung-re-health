"""Primitive validation for measurement values and absolute timestamps."""

import math


def is_measurement_number(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def is_epoch_millis(value):
    # Health observations use absolute epoch milliseconds; offsets and indexes do not.
    return type(value) is int and 100_000_000_000 <= value < 2**63

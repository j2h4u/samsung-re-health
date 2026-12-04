import math

import pytest

from samsung_health_cloud.measurement_values import is_epoch_millis, is_measurement_number


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, True),
        (10**1000, True),
        (1.5, True),
        (True, False),
        (math.inf, False),
        (math.nan, False),
        ("1", False),
        (None, False),
    ],
)
def test_measurement_number(value: object, expected: bool):
    assert is_measurement_number(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (100_000_000_000, True),
        (2**63 - 1, True),
        (99_999_999_999, False),
        (2**63, False),
        (100_000_000_000.0, False),
        (True, False),
        (None, False),
    ],
)
def test_epoch_millis(value: object, expected: bool):
    assert is_epoch_millis(value) is expected

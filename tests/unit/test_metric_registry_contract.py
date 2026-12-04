import json
import pathlib

import pytest

from samsung_health_cloud.metric_definitions import load_registry


def test_load_registry_accepts_valid_partial_schema(tmp_path: pathlib.Path):
    registry_path = tmp_path / "metric-registry" / "registry.json"
    registry_path.parent.mkdir()
    schemas = {"com.samsung.health.weight": {"fields": [{"path": ["weight"]}]}}
    registry_path.write_text(json.dumps({"version": 1, "schemas": schemas}))

    loaded, status = load_registry(tmp_path / "cache.sqlite3")

    assert status == "available"
    assert loaded == schemas


@pytest.mark.parametrize(
    "field",
    [
        {"path": "weight"},
        {"path": [1]},
        {"attributes": {"unit": 1}},
    ],
)
def test_load_registry_rejects_invalid_field_shapes(
    tmp_path: pathlib.Path, field: dict[str, object]
):
    registry_path = tmp_path / "metric-registry" / "registry.json"
    registry_path.parent.mkdir()
    schemas = {"com.samsung.health.weight": {"fields": [field]}}
    registry_path.write_text(json.dumps({"version": 1, "schemas": schemas}))

    loaded, status = load_registry(tmp_path / "cache.sqlite3")

    assert (loaded, status) == ({}, "unavailable")

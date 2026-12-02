import json
from pathlib import Path
from typing import cast

import jsonschema
import pytest

from samsung_health_cloud.serialization import envelope, error_envelope

SCHEMAS_DIR = Path(__file__).parent.parent.parent / "schemas" / "cli" / "v1"


def _load_schema(path: Path) -> dict[str, object]:
    parsed: object = cast("object", json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(parsed, dict):
        raise ValueError(f"schema must be an object: {path}")
    schema: dict[str, object] = {}
    for key, value in parsed.items():
        if not isinstance(key, str):
            raise ValueError(f"schema keys must be strings: {path}")
        schema[key] = value
    return schema


@pytest.fixture
def response_envelope_schema() -> dict[str, object]:
    return _load_schema(SCHEMAS_DIR / "response-envelope.schema.json")


@pytest.fixture
def error_envelope_schema() -> dict[str, object]:
    return _load_schema(SCHEMAS_DIR / "error-envelope.schema.json")


def test_response_envelope_schema_validation(response_envelope_schema: dict[str, object]):
    payload = envelope({"count": 42, "items": ["a", "b"]}, meta={"execution_ms": 12})
    jsonschema.validate(instance=payload, schema=response_envelope_schema)
    assert payload["ok"] is True
    assert payload["schema_version"] == "1.0"
    data = payload["data"]
    assert isinstance(data, dict)
    assert data["count"] == 42


def test_error_envelope_schema_validation(error_envelope_schema: dict[str, object]):
    payload = error_envelope("auth_required", "Master authentication token is missing or expired")
    jsonschema.validate(instance=payload, schema=error_envelope_schema)
    assert payload["ok"] is False
    assert payload["schema_version"] == "1.0"
    error = payload["error"]
    assert isinstance(error, dict)
    assert error["code"] == "auth_required"

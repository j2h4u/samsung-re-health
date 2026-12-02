import base64
import gzip
import json

import pytest

from samsung_health_cloud.record_output import project_sql_record


def test_generic_projection_removes_private_fields_recursively():
    record = {
        "new_metric": 12.5,
        "valid": True,
        "ordinary": "hello",
        "intensity": "moderate",
        "activity": "strength",
        "goal_type_id": 3,
        "nested": [{"other": True, "startLatitude": 45.1, "route_id": "abc"}],
        "deviceUuid": "private",
        "data_key": "key",
        "__metadata": "private",
        "memo": "private",
        "link": "https://example.com/private",
        "token": "secret",
    }
    assert project_sql_record(record, binary_fields=frozenset()) == {
        "new_metric": 12.5,
        "valid": True,
        "ordinary": "hello",
        "intensity": "moderate",
        "activity": "strength",
        "goal_type_id": 3,
        "nested": [{"other": True}],
    }


def test_embedded_json_is_sanitized_and_opaque_binary_is_omitted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("samsung_health_cloud.record_output.MAX_INFLATED", 32 * 1024)
    compressed = base64.b64encode(
        gzip.compress(json.dumps({"value": 3, "longitude": 4}).encode())
    ).decode()
    record = {
        "payload": compressed,
        "binary": base64.b64encode(b"\x00\x01\x02\x03\x04\x05").decode(),
        "bytes": b"private",
        "large": "[" + " " * 33000 + "]",
    }
    assert project_sql_record(record, binary_fields=frozenset({"binary"})) == {
        "payload": {"value": 3}
    }


def test_array_positions_are_preserved():
    assert project_sql_record({"values": [1, "https://example.com", 2]}) == {"values": [1, None, 2]}


def test_embedded_json_is_sanitized():
    assert project_sql_record({"data": '{"value": 2, "location_data": [1, 2]}'}) == {
        "data": {"value": 2}
    }

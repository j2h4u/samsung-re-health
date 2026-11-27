import base64
import gzip
import json
import zlib

import pytest

from samsung_health_cloud.stored_payloads import decode_payload


def test_nested_compressed_json():
    values = [{"start_time": 1700000000000, "score": 7}]
    for compressed in (
        gzip.compress(json.dumps(values).encode()),
        zlib.compress(json.dumps(values).encode()),
    ):
        assert decode_payload(base64.b64encode(compressed).decode()) == values
    assert decode_payload({"nested": json.dumps(values)}) == {"nested": values}


def test_limits_corruption_and_nonfinite():
    bomb = base64.b64encode(gzip.compress(b"[" + b" " * 1000 + b"]")).decode()
    with pytest.raises(ValueError, match="size limit"):
        decode_payload(bomb, max_size=100)
    with pytest.raises(ValueError, match="compressed"):
        decode_payload(base64.b64encode(b"\x1f\x8bgarbage").decode())
    for value in ("[NaN]", "[Infinity]", [float("-inf")]):
        with pytest.raises(ValueError, match="non-finite"):
            decode_payload(value)

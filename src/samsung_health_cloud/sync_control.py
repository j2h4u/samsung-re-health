from __future__ import annotations

import http.client
import json
from pathlib import Path
from typing import cast

from .unix_http import UnixHTTPConnection

_MAX_RESPONSE_BYTES = 65536


def request(path: str | Path, method: str, endpoint: str) -> dict[str, object]:
    connection = UnixHTTPConnection(path, timeout=2)
    try:
        connection.request(method, endpoint)
        response = connection.getresponse()
        body = response.read(_MAX_RESPONSE_BYTES + 1)
        if response.status not in (200, 202) or len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError("sync worker returned an invalid response")
        result = cast(object, json.loads(body))
        if not isinstance(result, dict):
            raise ValueError("sync worker returned an invalid response")
        result = cast(dict[str, object], result)
        if method == "POST" and not isinstance(result.get("run_id"), str):
            raise ValueError("sync worker returned no run ID")
        return result
    except http.client.HTTPException as exc:
        raise ValueError("sync worker returned an invalid response") from exc
    finally:
        connection.close()

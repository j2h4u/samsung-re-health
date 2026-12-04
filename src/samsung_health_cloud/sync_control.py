from __future__ import annotations

import http.client
import json
import socket
from pathlib import Path
from typing import cast

_MAX_RESPONSE_BYTES = 65536


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str | Path):
        super().__init__("localhost", timeout=2)
        self.path = str(path)

    def connect(self):
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("Sync worker requires Unix stream socket support")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def request(path: str | Path, method: str, endpoint: str) -> dict[str, object]:
    connection = _UnixConnection(path)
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

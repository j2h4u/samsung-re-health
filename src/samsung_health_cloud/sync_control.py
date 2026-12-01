from __future__ import annotations

import http.client
import json
import socket
from pathlib import Path


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str | Path):
        super().__init__("localhost", timeout=2)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def request(path: str | Path, method: str, endpoint: str) -> dict:
    connection = _UnixConnection(path)
    try:
        connection.request(method, endpoint)
        response = connection.getresponse()
        body = response.read(65537)
        if response.status not in (200, 202) or len(body) > 65536:
            raise ValueError("sync worker returned an invalid response")
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError("sync worker returned an invalid response")
        if method == "POST" and not isinstance(result.get("run_id"), str):
            raise ValueError("sync worker returned no run ID")
        return result
    except http.client.HTTPException as exc:
        raise ValueError("sync worker returned an invalid response") from exc
    finally:
        connection.close()

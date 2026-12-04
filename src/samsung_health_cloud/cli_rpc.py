from __future__ import annotations

import codecs
import http.client
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import cast

DEFAULT_SOCKET = "/run/shmcp/admin/cli.sock"
MAX_REQUEST = 65536


class _Connection(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost")
        self.path = path

    def connect(self):
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("CLI RPC requires Unix stream socket support")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.path)


def request(path: str, argv: list[str]) -> int:
    connection = _Connection(path)
    try:
        body = json.dumps(argv).encode()
        if len(body) > MAX_REQUEST:
            raise ValueError("CLI arguments are too large")
        connection.request("POST", "/cli", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != HTTPStatus.OK:
            raise ValueError("CLI service rejected the request")
        stdout_size = int(response.getheader("X-Stdout-Length", "-1"))
        stderr_size = int(response.getheader("X-Stderr-Length", "-1"))
        status = int(response.getheader("X-Exit-Code", "-1"))
        if min(stdout_size, stderr_size, status) < 0:
            raise ValueError("CLI service returned an invalid response")
        for stream, size in ((sys.stdout, stdout_size), (sys.stderr, stderr_size)):
            decoder = codecs.getincrementaldecoder("utf-8")()
            while size:
                chunk = response.read(min(size, 65536))
                if not chunk:
                    raise ValueError("CLI service returned an incomplete response")
                size -= len(chunk)
                stream.write(decoder.decode(chunk, final=size == 0))
        return status
    except (OSError, http.client.HTTPException, ValueError, UnicodeError) as exc:
        sys.stderr.write(f"error: CLI service unavailable: {exc}\n")
        return 5
    finally:
        connection.close()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "-1"))
            if self.path != "/cli" or not 0 <= size <= MAX_REQUEST:
                raise ValueError
            payload = cast(object, json.loads(self.rfile.read(size)))
            if not isinstance(payload, list):
                raise ValueError
            values = cast(list[object], payload)
            if not all(isinstance(arg, str) for arg in values):
                raise ValueError
            argv = cast(list[str], values)
        except (ValueError, UnicodeError):
            self.send_error(400)
            return
        env = os.environ.copy()
        env.pop("SAMSUNG_HEALTH_CLI_SOCKET", None)
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            # The private socket can pass CLI arguments to this fixed Python module.
            result = subprocess.run(  # noqa: S603
                [sys.executable, "-m", "samsung_health_cloud.cli", *argv],
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                env=env,
                check=False,
            )
            stdout_size, stderr_size = stdout.tell(), stderr.tell()
            self.send_response(200)
            self.send_header("Content-Length", str(stdout_size + stderr_size))
            self.send_header("X-Stdout-Length", str(stdout_size))
            self.send_header("X-Stderr-Length", str(stderr_size))
            self.send_header("X-Exit-Code", str(result.returncode if result.returncode >= 0 else 1))
            self.end_headers()
            for stream in (stdout, stderr):
                stream.seek(0)
                shutil.copyfileobj(stream, self.wfile)


def main() -> None:
    if not hasattr(socketserver, "ThreadingUnixStreamServer"):
        raise SystemExit("CLI RPC server requires Unix stream socket support")

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    path = Path(os.environ.get("SAMSUNG_HEALTH_CLI_SOCKET", DEFAULT_SOCKET))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    Path(path.parent).chmod(0o700)
    path.unlink(missing_ok=True)
    try:
        previous_umask = os.umask(0o177)
        try:
            server = Server(str(path), _Handler)
        finally:
            os.umask(previous_umask)
        with server:
            server.serve_forever()
    finally:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

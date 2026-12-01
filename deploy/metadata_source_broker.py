#!/usr/bin/env python3
"""Serve narrow local metadata projections over a private Unix socket."""

import argparse
import json
import os
import socket
import socketserver
import sqlite3
import stat
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from manifest_metadata import read_manifest_metadata
from metric_registry_sources import SourceError, discover


def serve(socket_path: Path, cache: Path, sources: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            try:
                if self.path == "/names":
                    result = discover(cache, None, sources)
                elif self.path == "/manifests":
                    result = read_manifest_metadata(cache)
                else:
                    self.send_error(404)
                    return
                body = json.dumps(result).encode()
            except (OSError, sqlite3.Error, ValueError, SourceError):
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    if socket_path.exists():
        if not stat.S_ISSOCK(socket_path.stat().st_mode):
            raise ValueError("socket path is not a socket")
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect(str(socket_path))
            except ConnectionRefusedError:
                socket_path.unlink()
            else:
                raise ValueError("socket is already in use")
    previous_umask = os.umask(0o177)
    try:
        server = socketserver.UnixStreamServer(str(socket_path), Handler)
    finally:
        os.umask(previous_umask)
    with server:
        server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--source-dir", required=True, type=Path)
    args = parser.parse_args()
    serve(args.socket, args.cache, args.source_dir)


if __name__ == "__main__":
    main()

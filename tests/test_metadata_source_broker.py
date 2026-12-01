import http.client
import json
import socket
import sqlite3
import subprocess
import time
from pathlib import Path


def test_broker_serves_only_metadata(tmp_path: Path) -> None:
    cache = tmp_path / "health.sqlite3"
    with sqlite3.connect(cache) as db:
        db.execute(
            "CREATE TABLE manifests (manifest_id, schema_revision, manifest_version, push_id)"
        )
        db.execute("INSERT INTO manifests VALUES ('com.samsung.health.sleep', 2, 1, 'secret')")
        db.execute("CREATE TABLE documents (private_record)")
        db.execute("INSERT INTO documents VALUES ('private health data')")
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "names.txt").write_text("com.samsung.health.steps\n")
    path = tmp_path / "source.sock"
    script = Path(__file__).parents[1] / "deploy" / "metadata_source_broker.py"
    process = subprocess.Popen(
        [
            "/usr/bin/python3",
            str(script),
            "--socket",
            str(path),
            "--cache",
            str(cache),
            "--source-dir",
            str(sources),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5
        while not path.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert path.exists(), (
            process.stderr.read().decode() if process.poll() is not None else "not ready"
        )
        assert path.stat().st_mode & 0o777 == 0o600

        def request(method: str, target: str) -> tuple[int, bytes]:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.connect(str(path))
                connection.sendall(f"{method} {target} HTTP/1.0\r\n\r\n".encode())
                response = http.client.HTTPResponse(connection)
                response.begin()
                return response.status, response.read()

        status, body = request("GET", "/names")
        assert status == 200
        assert json.loads(body) == ["com.samsung.health.sleep", "com.samsung.health.steps"]
        status, body = request("GET", "/manifests")
        assert status == 200
        assert json.loads(body) == [
            {"manifest_id": "com.samsung.health.sleep", "schema_revision": 2, "manifest_version": 1}
        ]
        assert b"secret" not in body and b"private" not in body
        assert request("GET", "/documents")[0] == 404
        assert request("POST", "/names")[0] == 501
    finally:
        process.terminate()
        process.wait(timeout=5)
        process.stderr.close()

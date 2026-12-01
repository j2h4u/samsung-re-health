import json
import socketserver
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler

from samsung_health_cloud import metadata_worker
from samsung_health_cloud.child_process import JobProcess


def _block():
    time.sleep(30)
    return "success"


def test_deadline_terminates_child():
    process = JobProcess(_block, (), 0.1)
    process.start()
    end = time.monotonic() + 5
    outcome = None
    while outcome is None and time.monotonic() < end:
        outcome = process.poll()
        time.sleep(0.02)
    assert outcome == "timeout"
    assert not process.process.is_alive()


def test_independent_schedules_failure_and_restart(tmp_path, monkeypatch):
    started = []

    class Process:
        def __init__(self, target, args, timeout):
            self.name = args[0]
            started.append((self.name, timeout))

        def start(self):
            pass

        def poll(self):
            return "error" if self.name == "registry" else "success"

        def close(self):
            pass

    monkeypatch.setattr(metadata_worker, "JobProcess", Process)
    db = tmp_path / "schedule.db"
    args = (db, tmp_path / "socket", tmp_path / "auth", tmp_path / "registry")
    worker = metadata_worker.MetadataWorker(*args)
    now = datetime(2026, 12, 1, 22, 6, tzinfo=UTC)
    worker.tick(now)
    assert started == [("registry", 300), ("catalog", 90)]
    worker.tick(now)
    assert worker.stores["registry"].status().latest.outcome == "error"
    assert worker.stores["catalog"].status().latest.outcome == "success"
    worker.tick(datetime(2026, 12, 1, 22, 10, tzinfo=UTC))
    assert started == [("registry", 300), ("catalog", 90), ("catalog", 90)]
    worker.close()
    restarted = metadata_worker.MetadataWorker(*args)
    restarted.tick(datetime(2026, 12, 1, 22, 11, tzinfo=UTC))
    assert started[-1] == ("catalog", 90)
    assert len(started) == 4


def test_socket_input_uses_existing_operations(tmp_path, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            data = json.dumps(
                ["com.samsung.health.steps"]
                if self.path == "/names"
                else [
                    {
                        "manifest_id": "com.samsung.health.steps",
                        "schema_revision": 1,
                        "manifest_version": 1,
                    }
                ]
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    path = tmp_path / "source.sock"
    server = socketserver.UnixStreamServer(str(path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    observed = []

    def operation(data, *args):
        observed.append(json.loads(data))
        return 0

    monkeypatch.setattr(metadata_worker.metric_registry, "update", operation)
    monkeypatch.setattr(metadata_worker.catalog_observer, "observe", operation)
    try:
        for job in ("registry", "catalog"):
            assert (
                metadata_worker._execute(job, path, tmp_path / "auth", tmp_path / "registry")
                == "success"
            )
        assert observed == [
            ["com.samsung.health.steps"],
            [
                {
                    "manifest_id": "com.samsung.health.steps",
                    "schema_revision": 1,
                    "manifest_version": 1,
                }
            ],
        ]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_real_operations_receive_socket_payload_without_changing_stdin(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            rows = (
                ["com.samsung.health.steps"]
                if self.path == "/names"
                else [
                    {
                        "manifest_id": "com.samsung.health.steps",
                        "schema_revision": 1,
                        "manifest_version": 1,
                    }
                ]
            )
            data = json.dumps(rows).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)

    path = tmp_path / "source.sock"
    server = socketserver.UnixStreamServer(str(path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    seen = []

    class Resolver:
        def __init__(self, *args, **kwargs):
            pass

        def resolve(self, names):
            seen.append(names)
            return SimpleNamespace(
                entries=[SimpleNamespace(name=names[0], status="missing", manifest=None)]
            )

    for module in (metadata_worker.metric_registry, metadata_worker.catalog_observer):
        monkeypatch.setattr(module, "read_manifest_authorization", lambda path: "synthetic")
        monkeypatch.setattr(module, "ManifestResolver", Resolver)
        monkeypatch.setattr(module.ops_journal, "emit", lambda *args, **kwargs: None)
    original_stdin = sys.stdin
    output = tmp_path / "registry.json"
    try:
        for job in ("registry", "catalog"):
            assert metadata_worker._execute(job, path, tmp_path / "auth", output) == "success"
            assert sys.stdin is original_stdin
        assert seen == [["com.samsung.health.steps"], ["com.samsung.health.steps"]]
        assert json.loads(output.read_text())["names"] == ["com.samsung.health.steps"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

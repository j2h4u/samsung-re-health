import json
import socketserver
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler

import httpx
import pytest

from samsung_health_cloud import metadata_worker
from samsung_health_cloud.child_process import JobProcess
from samsung_health_cloud.schedule_store import ScheduleStore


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


def test_combined_schedule_reuses_registry_slot_and_ignores_catalog_slot(tmp_path, monkeypatch):
    started = []

    class Process:
        def __init__(self, target, args, timeout):
            started.append(timeout)

        def start(self):
            pass

        def poll(self):
            return "error"

        def close(self):
            pass

    monkeypatch.setattr(metadata_worker, "JobProcess", Process)
    database = tmp_path / "schedule.db"
    args = (database, tmp_path / "socket", tmp_path / "auth", tmp_path / "registry")
    previous_slot = datetime(2026, 11, 30, 22, 5, tzinfo=UTC)
    for job in ("catalog", "registry"):
        ScheduleStore(database, job).admit(previous_slot, previous_slot)

    worker = metadata_worker.MetadataWorker(*args)
    now = datetime(2026, 12, 1, 22, 5, tzinfo=UTC)
    worker.tick(now)
    worker.tick(now)
    assert worker.store.status().latest.outcome == "error"
    assert worker.store.status().handled_slot == now
    worker.close()

    restarted = metadata_worker.MetadataWorker(*args)
    restarted.tick(datetime(2026, 12, 1, 22, 10, tzinfo=UTC))
    assert started == [300]
    restarted.tick(datetime(2026, 12, 2, 22, 5, tzinfo=UTC))
    assert started == [300, 300]


@pytest.mark.parametrize("description_fails", [False, True])
def test_worker_shares_resolution_and_reports_before_updating(
    tmp_path, monkeypatch, capsys, description_fails
):
    active = "com.samsung.health.active"
    new = "com.samsung.health.new"
    cached = "com.samsung.health.cached"
    parent = "com.samsung.health.parent"
    inputs = {
        "/names": [active, new],
        "/manifests": [{"manifest_id": active, "schema_revision": 1, "manifest_version": 1}],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            data = json.dumps(inputs[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    auth = tmp_path / "auth.env"
    auth.write_text('SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION="synthetic"\n')
    auth.chmod(0o600)
    output = tmp_path / "registry.json"
    previous = {
        "version": 1,
        "names": [active, cached],
        "schemas": {
            cached: {"schema_revision": 2, "manifest_version": 2, "fields": []},
        },
    }
    output.write_text(json.dumps(previous))
    requests = []
    events = []

    def samsung(request):
        if request.method == "GET":
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["Authorization"] == "synthetic"
        mode = request.url.params["meta_only"]
        names = json.loads(request.content)["manifest_ids"]
        requests.append((mode, names))
        if mode == "false":
            assert events[-1][0] == ("catalog", "finished")
            assert events[-1][1]["changed"] is True
            if description_fails:
                return httpx.Response(503)
        rows = [
            {
                "manifest_id": name,
                "manifest_cn": 2,
                "manifest_ver": 2,
                "push_id": "synthetic-route",
                "parent": parent if name == new else None,
                "data": (
                    f'<manifest xmlns="http://schemas.samsung.com/2014/10/iot" '
                    f'id="{name}" version="2"/>'
                ),
            }
            for name in names
        ]
        return httpx.Response(200, json={"list": rows})

    real_client = httpx.Client

    def client(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(samsung))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(
        metadata_worker.metric_registry.ops_journal,
        "emit",
        lambda *args, **kwargs: events.append((args, kwargs)),
    )
    socket = tmp_path / "source.sock"
    with socketserver.UnixStreamServer(str(socket), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = metadata_worker._execute(socket, auth, output)
        finally:
            server.shutdown()
            thread.join()

    assert requests == [
        ("true", [active, cached, new]),
        ("true", [parent]),
        ("false", [active, new, parent]),
    ]
    report, update = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert report["counts"]["higher"] == 1
    assert sum(report["counts"].values()) == 1
    assert report["actionable"]["higher"][0]["name"] == active
    assert [kind for kind, _ in events] == [
        ("registry", "started"),
        ("catalog", "started"),
        ("catalog", "finished"),
        ("registry", "finished"),
    ]
    assert len({fields["run_id"] for _, fields in events}) == 1
    if description_fails:
        assert result == "error"
        assert update == {"error": "registry refresh failed"}
        assert json.loads(output.read_text()) == previous
    else:
        assert result == "success"
        assert update["updated"] == 3
        assert set(json.loads(output.read_text())["schemas"]) == {active, cached, new, parent}

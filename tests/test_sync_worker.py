import json
import multiprocessing
import signal
import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path

import pytest

from samsung_health_cloud import child_process, sync_worker
from samsung_health_cloud.schedule_store import ScheduleStore
from samsung_health_cloud.sync_control import request


@pytest.mark.parametrize(
    "outcome,journal_outcome",
    [
        ("success", "ok"),
        ("partial", "partial"),
        ("budget_exhausted", "partial"),
        ("error", "error"),
        ("timeout", "error"),
    ],
)
@pytest.mark.parametrize("fault", ["none", "commit", "journal"])
def test_finish_order_and_failures(tmp_path, monkeypatch, outcome, journal_outcome, fault):
    store = ScheduleStore(tmp_path / "schedule.sqlite")
    now = datetime.now(UTC)
    run = store.admit(now)
    store.claim(now)
    events = []

    def emit(*args, **kwargs):
        status = store.status()
        assert status.latest.id == run.id
        assert status.latest.outcome == outcome
        assert status.active is None
        if fault == "journal":
            raise RuntimeError("journal failure")
        events.append(kwargs["outcome"])

    monkeypatch.setattr(sync_worker.ops_journal, "emit", emit)
    if fault == "commit":

        def fail(*args):
            raise RuntimeError("commit failure")

        monkeypatch.setattr(store, "finish", fail)

    result = {"outcome": outcome, "counts": {"streams_ok": 1}}
    if fault == "none":
        sync_worker._finish(store, run.id, time.monotonic(), result)
    else:
        with pytest.raises(RuntimeError):
            sync_worker._finish(store, run.id, time.monotonic(), result)

    status = store.status()
    if fault == "commit":
        assert status.active.id == run.id
        assert status.latest is None
        store.recover()
        assert store.claim(now).id == run.id
    else:
        assert status.latest.outcome == outcome
        assert status.active is None
    assert events == ([journal_outcome] if fault == "none" else [])


def test_launch_failure_keeps_run_for_recovery_without_finished_event(tmp_path, monkeypatch):
    directory = tmp_path / "worker"
    directory.mkdir(mode=0o700)
    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    monkeypatch.setattr(
        sync_worker,
        "HealthCache",
        lambda path: type("Cache", (), {"hold_wal_sidecars": lambda self: nullcontext()})(),
    )

    def fail_start(self):
        raise RuntimeError("launch failure")

    monkeypatch.setattr(sync_worker.JobProcess, "start", fail_start)

    with pytest.raises(RuntimeError, match="launch failure"):
        sync_worker.serve(directory)
    store = ScheduleStore(directory / "schedule.sqlite3")
    run = store.status().active
    assert run.state == "running"
    with closing(sqlite3.connect(journal)) as db, db:
        assert db.execute("SELECT event FROM events").fetchall() == [("started",)]
    store.recover()
    assert store.claim(datetime.now(UTC)).id == run.id


def _slow_sync(*args, **kwargs):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
    return {"failed_manifests": 0, "synced_manifests": 1, "skipped_fresh": 0, "errors": []}


def _serve(path):
    sync_worker.synchronize = _slow_sync
    child_process.multiprocessing.get_context = lambda method: multiprocessing.context.ForkContext()
    sync_worker.serve(Path(path), timeout=0.4)


def test_requests_coalesce_and_timeout_is_recorded(tmp_path, monkeypatch):
    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    directory = tmp_path / "worker"
    process = multiprocessing.get_context("fork").Process(target=_serve, args=(str(directory),))
    process.start()
    path = directory / "request.sock"
    try:
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        first = request(path, "POST", "/sync")
        second = request(path, "POST", "/sync")
        assert first["run_id"] == second["run_id"]
        time.sleep(1)
        start = time.monotonic()
        assert request(path, "GET", "/sync/status")["active"]["id"] == first["run_id"]
        assert time.monotonic() - start < 1
        while time.monotonic() < deadline:
            status = request(path, "GET", "/sync/status")
            if status["latest"]:
                break
            time.sleep(0.05)
        assert status["latest"]["id"] == first["run_id"]
        assert status["latest"]["outcome"] == "timeout"
        assert status["active"] is None
        assert status["next_slot"]
        with closing(sqlite3.connect(journal)) as db, db:
            rows = db.execute(
                "SELECT event, run_id, outcome, duration_ms, fields FROM events ORDER BY id"
            ).fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("started", first["run_id"], None),
            ("finished", first["run_id"], "error"),
        ]
        assert rows[-1][3] >= 0
        assert json.loads(rows[-1][4]) == {}
    finally:
        process.terminate()
        process.join(5)
        assert not process.is_alive()


def test_managed_cli_admits_and_rejects_unsupported_flags(monkeypatch, capsys):
    from samsung_health_cloud import cli

    calls = []
    monkeypatch.setenv("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET", "/private/socket")
    monkeypatch.setattr(cli, "sync_request", lambda *args: calls.append(args) or {"run_id": "run"})
    assert cli.main(["sync", "--all-types", "--max-download-mib", "512"]) == 0
    assert calls == [("/private/socket", "POST", "/sync")]
    assert '"run_id": "run"' in capsys.readouterr().out
    assert cli.main(["sync", "--all-types", "--force"]) == 2
    assert len(calls) == 1
    assert cli.main(["sync-status"]) == 0
    assert calls[-1] == ("/private/socket", "GET", "/sync/status")


def test_restart_recovers_same_run(tmp_path):
    directory = tmp_path / "worker"
    context = multiprocessing.get_context("fork")
    first = context.Process(target=_serve, args=(str(directory),))
    first.start()
    path = directory / "request.sock"
    deadline = time.monotonic() + 10
    second = None
    try:
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        run_id = request(path, "POST", "/sync")["run_id"]
        first.terminate()
        first.join(5)
        path.unlink(missing_ok=True)
        second = context.Process(target=_serve, args=(str(directory),))
        second.start()
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        status = request(path, "GET", "/sync/status")
        run = status["active"] or status["latest"]
        assert run["id"] == run_id
    finally:
        if first.is_alive():
            first.terminate()
            first.join(5)
        if second is not None:
            second.terminate()
            second.join(5)


def test_sync_outcomes(monkeypatch):
    outcomes = [
        (
            {"failed_manifests": 0, "synced_manifests": 1, "skipped_fresh": 0, "errors": []},
            "success",
        ),
        ({"failed_manifests": 1, "synced_manifests": 0, "skipped_fresh": 0, "errors": []}, "error"),
        (
            {"failed_manifests": 1, "synced_manifests": 1, "skipped_fresh": 0, "errors": []},
            "partial",
        ),
        (
            {"failed_manifests": 1, "synced_manifests": 0, "skipped_fresh": 1, "errors": []},
            "partial",
        ),
        (
            {
                "failed_manifests": 1,
                "synced_manifests": 1,
                "skipped_fresh": 0,
                "errors": [{"error": "download budget exhausted"}],
            },
            "budget_exhausted",
        ),
    ]
    for result, expected in outcomes:
        monkeypatch.setattr(
            sync_worker, "synchronize", lambda *args, result=result, **kwargs: result
        )
        assert sync_worker._run_child("run")["outcome"] == expected


def _success_sync(*args, **kwargs):
    return {
        "failed_manifests": 0,
        "synced_manifests": 3,
        "skipped_fresh": 0,
        "fetched_records": 9,
        "written_records": 8,
        "downloaded_bytes": 42,
        "errors": [],
        "private": "must-not-appear",
    }


def _serve_success(path):
    sync_worker.synchronize = _success_sync
    child_process.multiprocessing.get_context = lambda method: multiprocessing.context.ForkContext()
    sync_worker.serve(Path(path), timeout=3)


def test_successful_sync_emits_one_sanitized_lifecycle(tmp_path, monkeypatch):
    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    directory = tmp_path / "worker"
    process = multiprocessing.get_context("fork").Process(
        target=_serve_success, args=(str(directory),)
    )
    process.start()
    path = directory / "request.sock"
    try:
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        while time.monotonic() < deadline:
            status = request(path, "GET", "/sync/status")
            if status["latest"]:
                break
            time.sleep(0.05)
        assert status["latest"]["outcome"] == "success"
        run_id = status["latest"]["id"]
        with closing(sqlite3.connect(journal)) as db, db:
            rows = db.execute(
                "SELECT event, run_id, outcome, duration_ms, fields FROM events ORDER BY id"
            ).fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [
            ("started", run_id, None),
            ("finished", run_id, "ok"),
        ]
        assert rows[-1][3] >= 0
        assert json.loads(rows[-1][4]) == {
            "streams_ok": 3,
            "streams_failed": 0,
            "documents_received": 9,
            "documents_written": 8,
            "bytes_downloaded": 42,
        }
        assert "must-not-appear" not in str(rows)
    finally:
        process.terminate()
        process.join(5)

import json
import multiprocessing
import signal
import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from functools import partial
from multiprocessing.context import ForkContext
from pathlib import Path
from typing import cast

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
def test_finish_order_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    journal_outcome: str,
    fault: str,
):
    store = ScheduleStore(tmp_path / "schedule.sqlite")
    now = datetime.now(UTC)
    run = store.admit(now)
    assert run is not None
    store.claim(now)
    events: list[str] = []

    def emit(*_args: object, **kwargs: object) -> None:
        status = store.status()
        latest = status.latest
        assert latest is not None
        assert latest.id == run.id
        assert latest.outcome == outcome
        assert status.active is None
        if fault == "journal":
            raise RuntimeError("journal failure")
        events.append(cast(str, kwargs["outcome"]))

    monkeypatch.setattr(sync_worker.ops_journal, "emit", emit)
    if fault == "commit":

        def fail(*_args: object) -> None:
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
        active = status.active
        assert active is not None
        assert active.id == run.id
        assert status.latest is None
        store.recover()
        recovered = store.claim(now)
        assert recovered is not None and recovered.id == run.id
    else:
        latest = status.latest
        assert latest is not None and latest.outcome == outcome
        assert status.active is None
    assert events == ([journal_outcome] if fault == "none" else [])


def test_launch_failure_keeps_run_for_recovery_without_finished_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    directory = tmp_path / "worker"
    directory.mkdir(mode=0o700)
    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    monkeypatch.setattr(
        sync_worker,
        "HealthCache",
        lambda _path: type("Cache", (), {"hold_wal_sidecars": lambda _self: nullcontext()})(),
    )

    def fail_start(_self: object) -> None:
        raise RuntimeError("launch failure")

    monkeypatch.setattr(sync_worker.JobProcess, "start", fail_start)

    with pytest.raises(RuntimeError, match="launch failure"):
        sync_worker.serve(directory)
    store = ScheduleStore(directory / "schedule.sqlite3")
    run = store.status().active
    assert run is not None
    assert run.state == "running"
    with closing(sqlite3.connect(journal)) as db, db:
        assert db.execute("SELECT event FROM events").fetchall() == [("started",)]
    store.recover()
    claimed = store.claim(datetime.now(UTC))
    assert claimed is not None and claimed.id == run.id


def _slow_sync(
    *_args: object, _started_path: str | None = None, **_kwargs: object
) -> dict[str, object]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if _started_path is not None:
        Path(_started_path).touch()
    time.sleep(30)
    return {"failed_manifests": 0, "synced_manifests": 1, "skipped_fresh": 0, "errors": []}


def _serve(path: str, timeout: float = 0.4, started_path: str | None = None) -> None:
    sync_worker.synchronize = partial(_slow_sync, _started_path=started_path)
    child_process.multiprocessing.get_context = lambda _method: ForkContext()
    sync_worker.serve(Path(path), timeout=timeout)


def test_requests_coalesce_and_timeout_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    directory = tmp_path / "worker"
    started_path = directory / "sync-started"
    process = multiprocessing.get_context("fork").Process(
        target=_serve, args=(str(directory), 3.0, str(started_path))
    )
    process.start()
    path = directory / "request.sock"
    try:
        deadline = time.monotonic() + 120
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        first = request(path, "POST", "/sync")
        second = request(path, "POST", "/sync")
        assert first["run_id"] == second["run_id"]
        while not started_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started_path.exists()
        start = time.monotonic()
        active = cast(dict[str, object], request(path, "GET", "/sync/status")["active"])
        assert active["id"] == first["run_id"]
        assert time.monotonic() - start < 2
        status: dict[str, object] = {}
        while time.monotonic() < deadline:
            status = request(path, "GET", "/sync/status")
            if status["latest"]:
                break
            time.sleep(0.05)
        latest = cast(dict[str, object], status["latest"])
        assert latest["id"] == first["run_id"]
        assert latest["outcome"] == "timeout"
        assert status["active"] is None
        assert status["next_slot"]
        with closing(sqlite3.connect(journal)) as db, db:
            rows = cast(
                list[tuple[str, str, str | None, int, str]],
                db.execute(
                    "SELECT event, run_id, outcome, duration_ms, fields FROM events ORDER BY id"
                ).fetchall(),
            )
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("started", first["run_id"], None),
            ("finished", first["run_id"], "error"),
        ]
        assert rows[-1][3] >= 0
        assert cast(dict[str, object], json.loads(rows[-1][4])) == {}
    finally:
        process.terminate()
        process.join(60)
        assert not process.is_alive()


def test_managed_cli_admits_and_rejects_unsupported_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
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
    assert '"status": "pending"' in capsys.readouterr().out


def test_cli_status_reports_worker_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from samsung_health_cloud import cli

    monkeypatch.setenv("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET", "/private/socket")

    def unavailable(*_args: object) -> None:
        raise OSError("private detail")

    monkeypatch.setattr(cli, "sync_request", unavailable)
    assert cli.main(["sync-status"]) == 0
    output = capsys.readouterr().out
    assert '"status": "worker_unavailable"' in output
    assert "private detail" not in output


def test_restart_recovers_same_run(tmp_path: Path):
    directory = tmp_path / "worker"
    context = multiprocessing.get_context("fork")
    first = context.Process(target=_serve, args=(str(directory),))
    first.start()
    path = directory / "request.sock"
    deadline = time.monotonic() + 120
    second = None
    try:
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        run_id = request(path, "POST", "/sync")["run_id"]
        first.terminate()
        first.join(60)
        path.unlink(missing_ok=True)
        second = context.Process(target=_serve, args=(str(directory),))
        second.start()
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        status = request(path, "GET", "/sync/status")
        run = cast(dict[str, object], status["active"] or status["latest"])
        assert run["id"] == run_id
    finally:
        if first.is_alive():
            first.terminate()
            first.join(60)
        if second is not None:
            second.terminate()
            second.join(60)


def test_sync_outcomes(monkeypatch: pytest.MonkeyPatch):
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
            "error",
        ),
        (
            {
                "failed_manifests": 1,
                "synced_manifests": 0,
                "skipped_fresh": 0,
                "unavailable_manifests": 1,
                "errors": [],
            },
            "partial",
        ),
        (
            {"failed_manifests": 0, "synced_manifests": 0, "skipped_fresh": 1, "errors": []},
            "error",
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
            sync_worker, "synchronize", lambda *_args, result=result, **_kwargs: result
        )
        assert sync_worker._run_child("run")["outcome"] == expected


@pytest.mark.parametrize(
    "exc,reason",
    [
        (sync_worker.AuthenticationError("private"), "login_required"),
        (sync_worker.NetworkError("private"), "cloud_unreachable"),
    ],
)
def test_child_records_only_fixed_failure_evidence(
    monkeypatch: pytest.MonkeyPatch, exc: Exception, reason: str
):
    def fail(*_args: object, **_kwargs: object) -> None:
        raise exc

    monkeypatch.setattr(sync_worker, "synchronize", fail)
    result = sync_worker._run_child("run")
    assert result == {"outcome": "error", "counts": {}, "failure_reason": reason}


def test_stream_evidence_is_only_attached_to_complete_failures(monkeypatch: pytest.MonkeyPatch):
    result = {
        "failed_manifests": 1,
        "synced_manifests": 0,
        "skipped_fresh": 0,
        "errors": [],
        "failure_reason": "cloud_unreachable",
    }
    monkeypatch.setattr(sync_worker, "synchronize", lambda *_args, **_kwargs: result)
    assert sync_worker._run_child("run")["failure_reason"] == "cloud_unreachable"
    result["synced_manifests"] = 1
    assert sync_worker._run_child("run")["failure_reason"] is None


def test_fresh_skips_do_not_hide_connection_failure(monkeypatch: pytest.MonkeyPatch):
    result = {
        "failed_manifests": 3,
        "synced_manifests": 0,
        "skipped_fresh": 1,
        "errors": [],
        "failure_reason": "cloud_unreachable",
    }
    monkeypatch.setattr(sync_worker, "synchronize", lambda *_args, **_kwargs: result)
    child = sync_worker._run_child("run")
    assert child["outcome"] == "error"
    assert child["failure_reason"] == "cloud_unreachable"


def _success_sync(*_args: object, **_kwargs: object) -> dict[str, object]:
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


def _serve_success(path: str) -> None:
    sync_worker.synchronize = _success_sync
    child_process.multiprocessing.get_context = lambda _method: ForkContext()
    sync_worker.serve(Path(path), timeout=3)


def test_successful_sync_emits_one_sanitized_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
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
        status: dict[str, object] = {}
        while time.monotonic() < deadline:
            status = request(path, "GET", "/sync/status")
            if status["latest"]:
                break
            time.sleep(0.05)
        latest = cast(dict[str, object], status["latest"])
        assert latest["outcome"] == "success"
        run_id = latest["id"]
        with closing(sqlite3.connect(journal)) as db, db:
            rows = cast(
                list[tuple[str, str, str | None, int, str]],
                db.execute(
                    "SELECT event, run_id, outcome, duration_ms, fields FROM events ORDER BY id"
                ).fetchall(),
            )
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("started", run_id, None),
            ("finished", run_id, "ok"),
        ]
        assert rows[-1][3] >= 0
        assert cast(dict[str, object], json.loads(rows[-1][4])) == {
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

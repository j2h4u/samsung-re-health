import multiprocessing
import signal
import time
from pathlib import Path

from samsung_health_cloud import child_process, sync_worker
from samsung_health_cloud.sync_control import request


def _slow_sync(*args, **kwargs):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
    return {"failed_manifests": 0, "synced_manifests": 1, "skipped_fresh": 0, "errors": []}


def _serve(path):
    sync_worker.synchronize = _slow_sync
    child_process.multiprocessing.get_context = lambda method: multiprocessing.context.ForkContext()
    sync_worker.serve(Path(path), timeout=0.4)


def test_requests_coalesce_and_timeout_is_recorded(tmp_path):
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
        assert sync_worker._run_child("run") == expected

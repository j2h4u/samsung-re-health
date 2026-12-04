from __future__ import annotations

import json
import os
import socket
import socketserver
import time
from dataclasses import asdict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TypedDict, cast

from . import ops_journal
from .cache import HealthCache
from .child_process import JobProcess
from .cloud_operations import SyncResult, synchronize
from .config import HealthConfig
from .exceptions import AuthenticationError, NetworkError
from .file_lock import SidecarLock, verify_directory_security
from .schedule_policy import SYNC_POLICY, CalendarSchedule
from .schedule_store import Run, ScheduleStore


class WorkerResult(TypedDict):
    outcome: str
    counts: dict[str, int]
    failure_reason: str | None


def _run_child(run_id: str) -> WorkerResult:
    try:
        result = synchronize(
            HealthConfig(),
            all_types=True,
            max_download_mib=SYNC_POLICY.max_download_mib,
            run_id=run_id,
        )
    except (AuthenticationError, NetworkError) as exc:
        reason = "login_required" if isinstance(exc, AuthenticationError) else "cloud_unreachable"
        return {"outcome": "error", "counts": {}, "failure_reason": reason}
    return _classify_result(result)


def _sync_outcome(result: SyncResult) -> str:
    if any(error["error"] == "download budget exhausted" for error in result["errors"]):
        return "budget_exhausted"
    if result["failed_manifests"]:
        return (
            "partial"
            if result["synced_manifests"] or result.get("unavailable_manifests", 0)
            else "error"
        )
    if result["skipped_fresh"] and not (
        result["synced_manifests"] or result.get("unavailable_manifests", 0)
    ):
        return "error"
    return "success"


def _classify_result(result: SyncResult) -> WorkerResult:
    outcome = _sync_outcome(result)
    values: dict[str, int | None] = {
        "streams_ok": result.get("synced_manifests"),
        "streams_failed": result.get("failed_manifests"),
        "documents_received": result.get("fetched_records"),
        "documents_written": result.get("written_records"),
        "bytes_downloaded": result.get("downloaded_bytes"),
    }
    counts = {
        name: value
        for name, value in values.items()
        if type(value) is int and 0 <= value <= 2**63 - 1
    }
    reason = result.get("failure_reason", "sync_failed") if outcome == "error" else None
    return {"outcome": outcome, "counts": counts, "failure_reason": reason}


def _finish(store: ScheduleStore, run_id: str, started: float, result: object) -> None:
    if isinstance(result, dict):
        result = cast(WorkerResult, result)
        outcome, counts = result["outcome"], result["counts"]
        reason = result.get("failure_reason")
    else:
        outcome, counts = cast(str, result), {}
        reason = "sync_failed"
    if outcome == "error" and reason is None:
        reason = "sync_failed"
    store.finish(run_id, outcome, datetime.now(UTC), reason)
    journal_outcome = {"success": "ok", "partial": "partial", "budget_exhausted": "partial"}.get(
        outcome, "error"
    )
    ops_journal.emit(
        "sync",
        "finished",
        run_id=run_id,
        outcome=journal_outcome,
        duration_ms=int((time.monotonic() - started) * 1000),
        **counts,
    )


def _json_datetime(value: object) -> str:
    return cast(datetime, value).isoformat()


class _Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        cast(socket.socket, self.connection).settimeout(1)

    def log_message(self, format: str, *_args: object) -> None:
        pass

    def _send(self, status: int, body: dict[str, object]) -> None:
        data = json.dumps(body, default=_json_datetime).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        if self.path != "/sync":
            self._send(404, {"error": "not found"})
            return
        run = cast(Run, cast(_Server, self.server).store.admit(datetime.now(UTC)))
        self._send(202, {"run_id": run.id, "state": run.state})

    def do_GET(self) -> None:
        if self.path != "/sync/status":
            self._send(404, {"error": "not found"})
            return
        status = asdict(cast(_Server, self.server).store.status())
        status["next_slot"] = cast(_Server, self.server).schedule.next_slot(datetime.now(UTC))
        self._send(200, status)


class _Server(socketserver.UnixStreamServer):
    allow_reuse_address = True
    timeout = 0.2
    store: ScheduleStore
    schedule: CalendarSchedule


def serve(directory: Path, *, timeout: float = SYNC_POLICY.timeout_seconds) -> None:
    verify_directory_security(directory)
    socket_path = directory / "request.sock"
    with (
        SidecarLock(directory / "owner.lock"),
        HealthCache(HealthConfig().cache_path).hold_wal_sidecars(),
    ):
        store = ScheduleStore(directory / "schedule.sqlite3", job="sync")
        store.recover()
        handled_slot = store.status().handled_slot
        socket_path.unlink(missing_ok=True)
        schedule = CalendarSchedule(SYNC_POLICY.zone, SYNC_POLICY.times)
        server = _Server(str(socket_path), _Handler)
        socket_path.chmod(0o600)
        server.store = store
        server.schedule = schedule
        active: tuple[str, float, JobProcess] | None = None
        try:
            while True:
                now = datetime.now(UTC)
                slot = schedule.latest_slot(now)
                if handled_slot is None or slot > handled_slot:
                    store.admit(now, slot=slot)
                    handled_slot = slot
                if active is None:
                    run = store.claim(now)
                    if run is not None:
                        store.update_phase(run.id, "syncing")
                        process = JobProcess(_run_child, (run.id,), timeout)
                        started = time.monotonic()
                        ops_journal.emit("sync", "started", run_id=run.id)
                        process.start()
                        active = (run.id, started, process)
                else:
                    run_id, started, process = active
                    outcome = process.poll()
                    if outcome is not None:
                        _finish(store, run_id, started, outcome)
                        active = None
                server.handle_request()
        finally:
            if active is not None:
                active[2].close()
            server.server_close()
            socket_path.unlink(missing_ok=True)


def main() -> None:
    serve(Path(os.environ.get("SAMSUNG_HEALTH_SYNC_DIR", "/run/samsung-health-sync")))


if __name__ == "__main__":
    main()

from __future__ import annotations

import json
import os
import socketserver
import time
from dataclasses import asdict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from . import ops_journal
from .cache import HealthCache
from .child_process import JobProcess
from .cloud_operations import synchronize
from .config import HealthConfig
from .file_lock import SidecarLock, verify_directory_security
from .schedule_policy import SYNC_POLICY, CalendarSchedule
from .schedule_store import ScheduleStore


def _run_child(run_id):
    result = synchronize(
        HealthConfig(), all_types=True, max_download_mib=SYNC_POLICY.max_download_mib, run_id=run_id
    )
    if any(error["error"] == "download budget exhausted" for error in result["errors"]):
        outcome = "budget_exhausted"
    elif result["failed_manifests"]:
        outcome = "partial" if result["synced_manifests"] or result["skipped_fresh"] else "error"
    else:
        outcome = "success"
    names = {
        "streams_ok": "synced_manifests",
        "streams_failed": "failed_manifests",
        "documents_received": "fetched_records",
        "documents_written": "written_records",
        "bytes_downloaded": "downloaded_bytes",
    }
    counts = {
        name: result[key]
        for name, key in names.items()
        if type(result.get(key)) is int and 0 <= result[key] <= 2**63 - 1
    }
    return {"outcome": outcome, "counts": counts}


def _record_finish(run_id, started, result):
    if isinstance(result, dict):
        outcome, counts = result["outcome"], result["counts"]
    else:
        outcome, counts = result, {}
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
    return outcome


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(1)

    def log_message(self, format, *args):
        pass

    def _send(self, status, body):
        data = json.dumps(body, default=lambda value: value.isoformat()).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/sync":
            self._send(404, {"error": "not found"})
            return
        run = self.server.store.admit(datetime.now(UTC))
        self._send(202, {"run_id": run.id, "state": run.state})

    def do_GET(self):
        if self.path != "/sync/status":
            self._send(404, {"error": "not found"})
            return
        status = asdict(self.server.store.status())
        status["next_slot"] = self.server.schedule.next_slot(datetime.now(UTC))
        self._send(200, status)


class _Server(socketserver.UnixStreamServer):
    allow_reuse_address = True
    timeout = 0.2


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
        os.chmod(socket_path, 0o600)
        server.store = store
        server.schedule = schedule
        process = None
        try:
            while True:
                now = datetime.now(UTC)
                slot = schedule.latest_slot(now)
                if handled_slot is None or slot > handled_slot:
                    store.admit(now, slot=slot)
                    handled_slot = slot
                if process is None:
                    run = store.claim(now)
                    if run is not None:
                        store.update_phase(run.id, "syncing")
                        process = JobProcess(_run_child, (run.id,), timeout)
                        started = time.monotonic()
                        ops_journal.emit("sync", "started", run_id=run.id)
                        try:
                            process.start()
                        except BaseException:
                            _record_finish(run.id, started, "error")
                            process = None
                            raise
                else:
                    outcome = process.poll()
                    if outcome is not None:
                        outcome = _record_finish(run.id, started, outcome)
                        store.finish(run.id, outcome, datetime.now(UTC))
                        process = None
                server.handle_request()
        finally:
            if process is not None:
                process.close()
            server.server_close()
            socket_path.unlink(missing_ok=True)


def main() -> None:
    serve(Path(os.environ.get("SAMSUNG_HEALTH_SYNC_DIR", "/run/samsung-health-sync")))


if __name__ == "__main__":
    main()

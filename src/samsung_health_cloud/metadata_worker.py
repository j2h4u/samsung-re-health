"""Run the daily metadata update from a private local source."""

from __future__ import annotations

import argparse
import time
from datetime import UTC, datetime
from datetime import time as clock_time
from pathlib import Path

import httpx

from . import metric_registry
from .child_process import JobProcess
from .file_lock import SidecarLock
from .schedule_policy import CalendarSchedule
from .schedule_store import ScheduleStore


def _read_source(client: httpx.Client, endpoint: str) -> str:
    with client.stream("GET", "http://localhost" + endpoint) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 1024 * 1024:
                raise ValueError("metadata input too large")
    return body.decode("utf-8")


def _execute(socket: Path, authorization: Path, output: Path) -> str:
    try:
        transport = httpx.HTTPTransport(uds=str(socket))
        with httpx.Client(transport=transport, timeout=10, trust_env=False) as client:
            names = _read_source(client, "/names")
            catalog = _read_source(client, "/manifests")
        result = metric_registry.update(names, authorization, output, catalog_data=catalog)
        return "success" if result == 0 else "error"
    except (httpx.HTTPError, OSError, UnicodeError, ValueError):
        return "error"


class MetadataWorker:
    def __init__(self, database: Path, socket: Path, authorization: Path, output: Path):
        self.args = (socket, authorization, output)
        self.schedule = CalendarSchedule("Asia/Almaty", (clock_time(3, 5),))
        self.store = ScheduleStore(database, "registry")
        self.handled = self.store.status().handled_slot
        self.running = None
        self.store.recover()

    def tick(self, now: datetime) -> None:
        slot = self.schedule.latest_slot(now)
        if self.handled is None or slot > self.handled:
            self.store.admit(now, slot)
            self.handled = slot
        if self.running is not None:
            run, process = self.running
            outcome = process.poll()
            if outcome is None:
                return
            self.store.finish(run.id, outcome, now)
            self.running = None
        run = self.store.claim(now)
        if run is None:
            return
        process = JobProcess(_execute, self.args, 300)
        try:
            process.start()
        except Exception:  # noqa: BLE001 - keep supervising after child startup fails
            process.close()
            self.store.finish(run.id, "error", now)
        else:
            self.running = run, process

    def close(self) -> None:
        if self.running is not None:
            _, process = self.running
            process.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-socket", type=Path, required=True)
    parser.add_argument("--authorization-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--schedule-db", type=Path, required=True)
    args = parser.parse_args(argv)
    with SidecarLock(args.schedule_db.parent / "metadata-owner.lock"):
        worker = MetadataWorker(
            args.schedule_db, args.source_socket, args.authorization_file, args.output
        )
        try:
            while True:
                worker.tick(datetime.now(UTC))
                time.sleep(0.2)
        finally:
            worker.close()


if __name__ == "__main__":
    main()

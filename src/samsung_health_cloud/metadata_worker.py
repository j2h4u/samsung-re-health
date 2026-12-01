"""Run scheduled registry and catalogue observations from a private metadata source."""

from __future__ import annotations

import argparse
import time
from datetime import UTC, datetime
from datetime import time as clock_time
from pathlib import Path

import httpx

from . import catalog_observer, metric_registry
from .child_process import JobProcess
from .file_lock import SidecarLock
from .schedule_policy import CalendarSchedule
from .schedule_store import ScheduleStore


def _execute(job: str, socket: Path, authorization: Path, output: Path) -> str:
    endpoint = "/names" if job == "registry" else "/manifests"
    try:
        transport = httpx.HTTPTransport(uds=str(socket))
        with (
            httpx.Client(transport=transport, timeout=10, trust_env=False) as client,
            client.stream("GET", "http://localhost" + endpoint) as response,
        ):
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > 1024 * 1024:
                    raise ValueError("metadata input too large")
        data = body.decode("utf-8")
        if job == "registry":
            result = metric_registry.update(data, authorization, output)
        else:
            result = catalog_observer.observe(data, authorization)
        return "success" if result == 0 else "error"
    except (httpx.HTTPError, OSError, UnicodeError, ValueError):
        return "error"


class MetadataWorker:
    def __init__(self, database: Path, socket: Path, authorization: Path, output: Path):
        self.args = (socket, authorization, output)
        self.jobs = {
            "registry": (CalendarSchedule("Asia/Almaty", (clock_time(3, 5),)), 300),
            "catalog": (CalendarSchedule("Asia/Almaty", (clock_time(3, 10),)), 90),
        }
        self.stores = {name: ScheduleStore(database, name) for name in self.jobs}
        self.handled = {name: store.status().handled_slot for name, store in self.stores.items()}
        self.running = {}
        for store in self.stores.values():
            store.recover()

    def tick(self, now: datetime) -> None:
        for name, (schedule, deadline) in self.jobs.items():
            store = self.stores[name]
            slot = schedule.latest_slot(now)
            if self.handled[name] is None or slot > self.handled[name]:
                store.admit(now, slot)
                self.handled[name] = slot
            if name in self.running:
                run, process = self.running[name]
                outcome = process.poll()
                if outcome is not None:
                    store.finish(run.id, outcome, now)
                    del self.running[name]
            if name not in self.running:
                run = store.claim(now)
                if run is not None:
                    process = JobProcess(_execute, (name, *self.args), deadline)
                    try:
                        process.start()
                    except Exception:  # noqa: BLE001 - isolate startup failures between jobs
                        process.close()
                        store.finish(run.id, "error", now)
                    else:
                        self.running[name] = (run, process)

    def close(self) -> None:
        for _, process in self.running.values():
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

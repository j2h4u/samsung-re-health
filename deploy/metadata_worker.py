"""Run the daily metadata update from a private local source."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from datetime import UTC, datetime
from datetime import time as clock_time
from pathlib import Path
from typing import cast

from samsung_health_cloud import metric_registry
from samsung_health_cloud.child_process import JobProcess
from samsung_health_cloud.file_lock import SidecarLock
from samsung_health_cloud.schedule_policy import CalendarSchedule
from samsung_health_cloud.schedule_store import ScheduleStore

if __package__:
    from .manifest_metadata import read_manifest_metadata
    from .metric_registry_sources import SourceError, discover
else:
    from manifest_metadata import read_manifest_metadata
    from metric_registry_sources import SourceError, discover


def _execute(cache: Path, sources: Path, authorization: Path, output: Path) -> str:
    try:
        names = json.dumps(discover(cache, None, sources))
        catalog = json.dumps(read_manifest_metadata(cache))
        result = metric_registry.update(names, authorization, output, catalog_data=catalog)
        return "success" if result == 0 else "error"
    except (OSError, sqlite3.Error, UnicodeError, ValueError, SourceError):
        return "error"


class MetadataWorker:
    def __init__(
        self, database: Path, cache: Path, sources: Path, authorization: Path, output: Path
    ):
        self.args = (cache, sources, authorization, output)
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
            self.store.finish(run.id, cast("str", outcome), now)
            self.running = None
        run = self.store.claim(now)
        if run is None:
            return
        process = JobProcess(_execute, self.args, 300)
        try:
            process.start()
        except Exception:  # noqa: BLE001 - Close the claimed run even if the child fails to start.
            process.close()
            self.store.finish(run.id, "error", now)
        else:
            self.running = run, process

    def close(self) -> None:
        if self.running is not None:
            _, process = self.running
            process.close()


class _Args(argparse.Namespace):
    cache: Path
    source_dir: Path
    authorization_file: Path
    output: Path
    schedule_db: Path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--authorization-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--schedule-db", type=Path, required=True)
    args = parser.parse_args(argv, namespace=_Args())
    with SidecarLock(args.schedule_db.parent / "metadata-owner.lock"):
        worker = MetadataWorker(
            args.schedule_db, args.cache, args.source_dir, args.authorization_file, args.output
        )
        try:
            while True:
                worker.tick(datetime.now(UTC))
                time.sleep(0.2)
        finally:
            worker.close()


if __name__ == "__main__":
    main()

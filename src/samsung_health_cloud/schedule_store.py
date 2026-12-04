from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator, cast
from uuid import uuid4


def _stamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@dataclass(frozen=True)
class Run:
    id: str
    state: str
    requested_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    outcome: str | None
    phase: str | None


@dataclass(frozen=True)
class ScheduleStatus:
    active: Run | None
    latest: Run | None
    last_success: datetime | None
    handled_slot: datetime | None


def _run(row: sqlite3.Row | None) -> Run | None:
    if row is None:
        return None
    return Run(
        cast(str, row["id"]),
        cast(str, row["state"]),
        cast(datetime, _datetime(cast(str | None, row["requested_at"]))),
        _datetime(cast(str | None, row["started_at"])),
        _datetime(cast(str | None, row["finished_at"])),
        cast(str | None, row["outcome"]),
        cast(str | None, row["phase"]),
    )


class ScheduleStore:
    """Durable admission; recover only while holding the exclusive process owner lock."""

    def __init__(self, path: Path, job: str = "sync") -> None:
        self.path = path
        self.job = job
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS schedules (
                    job TEXT PRIMARY KEY, handled_slot TEXT, last_success TEXT
                );
                CREATE TABLE IF NOT EXISTS runs (
                    job TEXT NOT NULL, id TEXT PRIMARY KEY, state TEXT NOT NULL,
                    requested_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                    outcome TEXT, phase TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs(job)
                    WHERE state IN ('pending', 'running');
            """)
            db.execute("INSERT OR IGNORE INTO schedules(job) VALUES (?)", (job,))

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def admit(self, now: datetime, slot: datetime | None = None) -> Run | None:
        requested = _stamp(now)
        scheduled = _stamp(slot) if slot is not None else None
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = cast(
                sqlite3.Row,
                db.execute("SELECT * FROM schedules WHERE job=?", (self.job,)).fetchone(),
            )
            row = cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT * FROM runs WHERE job=? AND state IN ('pending','running')", (self.job,)
                ).fetchone(),
            )
            if scheduled is not None:
                if state["handled_slot"] is not None and scheduled <= state["handled_slot"]:
                    return _run(row)
                db.execute("UPDATE schedules SET handled_slot=? WHERE job=?", (scheduled, self.job))
            if row is None:
                run_id = uuid4().hex
                db.execute(
                    "INSERT INTO runs(job,id,state,requested_at) VALUES (?,?, 'pending',?)",
                    (self.job, run_id, requested),
                )
                row = cast(
                    sqlite3.Row | None,
                    db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone(),
                )
            return _run(row)

    def claim(self, now: datetime) -> Run | None:
        with self._connect() as db:
            query = "SELECT * FROM runs WHERE job=? AND state='pending'"
            if db.execute(query, (self.job,)).fetchone() is None:
                return None
            db.execute("BEGIN IMMEDIATE")
            row = cast(sqlite3.Row | None, db.execute(query, (self.job,)).fetchone())
            if row is None:
                return None
            db.execute(
                "UPDATE runs SET state='running', started_at=? WHERE id=?", (_stamp(now), row["id"])
            )
            return _run(
                cast(
                    sqlite3.Row | None,
                    db.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone(),
                )
            )

    def update_phase(self, run_id: str, phase: str) -> None:
        with self._connect() as db:
            result = db.execute(
                "UPDATE runs SET phase=? WHERE job=? AND id=? AND state='running'",
                (phase, self.job, run_id),
            )
            if result.rowcount != 1:
                raise ValueError("run is not running")

    def finish(self, run_id: str, outcome: str, now: datetime) -> Run:
        if outcome not in {"success", "partial", "error", "timeout", "budget_exhausted"}:
            raise ValueError("invalid outcome")
        finished = _stamp(now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                "UPDATE runs SET state='finished', outcome=?, finished_at=? WHERE job=? AND id=? AND state='running'",
                (outcome, finished, self.job, run_id),
            )
            if result.rowcount != 1:
                raise ValueError("run is not running")
            if outcome == "success":
                db.execute("UPDATE schedules SET last_success=? WHERE job=?", (finished, self.job))
            db.execute(
                "DELETE FROM runs WHERE job=? AND state='finished' AND id<>?", (self.job, run_id)
            )
            return cast(
                Run,
                _run(
                    cast(
                        sqlite3.Row | None,
                        db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone(),
                    )
                ),
            )

    def recover(self) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE runs SET state='pending', started_at=NULL WHERE job=? AND state='running'",
                (self.job,),
            )

    def status(self) -> ScheduleStatus:
        with self._connect() as db:
            db.execute("BEGIN")
            state = cast(
                sqlite3.Row,
                db.execute("SELECT * FROM schedules WHERE job=?", (self.job,)).fetchone(),
            )
            active = cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT * FROM runs WHERE job=? AND state IN ('pending','running')", (self.job,)
                ).fetchone(),
            )
            latest = cast(
                sqlite3.Row | None,
                db.execute(
                    "SELECT * FROM runs WHERE job=? AND state='finished'", (self.job,)
                ).fetchone(),
            )
            return ScheduleStatus(
                _run(active),
                _run(latest),
                _datetime(cast(str | None, state["last_success"])),
                _datetime(cast(str | None, state["handled_slot"])),
            )

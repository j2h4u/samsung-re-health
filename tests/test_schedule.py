import pathlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, time, timedelta

import pytest

from samsung_health_cloud.schedule_policy import CalendarSchedule
from samsung_health_cloud.schedule_store import ScheduleStore


def test_calendar_slots_and_day_rollover():
    # Hourly schedules list all hours; daily jobs have a single entry.
    schedule = CalendarSchedule(
        "Asia/Almaty", tuple(time(h, m) for h in range(24) for m in (20, 50))
    )
    now = datetime(2026, 12, 1, 19, 21, tzinfo=UTC)
    assert schedule.latest_slot(now) == datetime(2026, 12, 1, 19, 20, tzinfo=UTC)
    assert schedule.next_slot(now) == datetime(2026, 12, 1, 19, 50, tzinfo=UTC)
    daily = CalendarSchedule("Asia/Almaty", (time(3, 5),))
    assert daily.latest_slot(now) == datetime(2026, 12, 1, 22, 5, tzinfo=UTC) - timedelta(days=1)
    assert daily.next_slot(now) == datetime(2026, 12, 1, 22, 5, tzinfo=UTC)
    with pytest.raises(ValueError):
        daily.latest_slot(now.replace(tzinfo=None))


def test_admission_race_catchup_recovery_and_outcomes(tmp_path: pathlib.Path):
    path = tmp_path / "schedule.sqlite3"
    now = datetime(2026, 12, 2, tzinfo=UTC)
    slot = now - timedelta(minutes=10)
    store = ScheduleStore(path)
    with ThreadPoolExecutor(max_workers=12) as executor:
        runs = list(
            executor.map(
                lambda i: ScheduleStore(path).admit(now, slot if i == 0 else None), range(24)
            )
        )
    assert all(run is not None for run in runs)
    assert len({run.id for run in runs if run is not None}) == 1
    run = store.claim(now)
    assert run is not None
    store.update_phase(run.id, "fetch")
    store.recover()
    active = store.status().active
    assert active is not None and active.phase == "fetch"
    reclaimed = store.claim(now)
    assert reclaimed is not None and reclaimed.id == run.id
    store.finish(run.id, "partial", now)
    assert store.status().last_success is None
    assert store.admit(now, slot) is None
    assert store.admit(now, slot - timedelta(days=1)) is None
    next_run = store.admit(now, slot + timedelta(minutes=30))
    assert next_run is not None
    assert next_run.id != run.id
    store.claim(now)
    store.finish(next_run.id, "success", now)
    assert store.status().last_success == now
    assert store.status().handled_slot == slot + timedelta(minutes=30)
    latest = store.status().latest
    assert latest is not None and latest.id == next_run.id
    other = ScheduleStore(path, "other")
    timed_out = other.admit(now)
    assert timed_out is not None
    other.claim(now)
    other.finish(timed_out.id, "timeout", now)
    latest = other.status().latest
    assert latest is not None and latest.outcome == "timeout"
    assert other.status().last_success is None


def test_budget_exhaustion_is_a_distinct_outcome(tmp_path: pathlib.Path):
    from datetime import UTC, datetime

    from samsung_health_cloud.schedule_store import ScheduleStore

    store = ScheduleStore(tmp_path / "state.sqlite3")
    now = datetime.now(UTC)
    run = store.admit(now)
    assert run is not None
    store.claim(now)
    store.finish(run.id, "budget_exhausted", now)
    latest = store.status().latest
    assert latest is not None and latest.outcome == "budget_exhausted"
    assert store.status().last_success is None


def test_empty_claim_does_not_wait_for_writer(tmp_path: pathlib.Path):
    path = tmp_path / "schedule.sqlite3"
    store = ScheduleStore(path)
    with (
        closing(sqlite3.connect(path)) as writer,
        writer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        writer.execute("BEGIN IMMEDIATE")
        future = executor.submit(store.claim, datetime.now(UTC))
        assert future.result(timeout=1) is None


def test_existing_database_migrates_and_persists_failure_reason(tmp_path: pathlib.Path):
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE schedules(job TEXT PRIMARY KEY, handled_slot TEXT, last_success TEXT);
            CREATE TABLE runs(job TEXT NOT NULL, id TEXT PRIMARY KEY, state TEXT NOT NULL,
                requested_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, outcome TEXT, phase TEXT);
            INSERT INTO schedules VALUES ('sync', NULL, NULL);
            INSERT INTO runs VALUES ('sync', 'old', 'finished', '2026-01-01T00:00:00+00:00',
                NULL, '2026-01-01T00:00:00+00:00', 'error', NULL);
        """)
    store = ScheduleStore(path)
    old_latest = store.status().latest
    assert old_latest is not None
    assert old_latest.failure_reason is None
    assert store.status().connection_failure_since is None
    assert store.status().connection_failure_count == 0
    now = datetime.now(UTC)
    run = store.admit(now)
    assert run is not None
    store.claim(now)
    store.finish(run.id, "error", now, "login_required")
    latest = ScheduleStore(path).status().latest
    assert latest is not None and latest.failure_reason == "login_required"


def test_connection_failure_streak_survives_restart_and_resets(tmp_path: pathlib.Path):
    path = tmp_path / "streak.sqlite3"
    now = datetime.now(UTC)
    for index, (outcome, reason, count, since_index, last_index, expected_reason) in enumerate(
        [
            ("error", "cloud_unreachable", 1, 0, 0, "cloud_unreachable"),
            ("error", "cloud_unreachable", 2, 0, 1, "cloud_unreachable"),
            ("error", "login_required", 3, 0, 2, "login_required"),
            ("timeout", "sync_failed", 3, 0, 2, "login_required"),
            ("error", "sync_failed", 3, 0, 2, "login_required"),
            ("partial", None, 0, None, None, None),
            ("error", "cloud_unreachable", 1, 6, 6, "cloud_unreachable"),
            ("budget_exhausted", None, 0, None, None, None),
            ("error", "login_required", 1, 8, 8, "login_required"),
            ("success", None, 0, None, None, None),
        ]
    ):
        store = ScheduleStore(path)
        finished = now + timedelta(minutes=index)
        run = store.admit(finished)
        assert run is not None
        store.claim(finished)
        store.finish(run.id, outcome, finished, reason)
        status = ScheduleStore(path).status()
        assert status.connection_failure_count == count
        assert status.connection_failure_since == (
            now + timedelta(minutes=since_index) if since_index is not None else None
        )
        assert status.connection_failure_last_at == (
            now + timedelta(minutes=last_index) if last_index is not None else None
        )
        assert status.connection_failure_reason == expected_reason

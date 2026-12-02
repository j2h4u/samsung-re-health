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


def test_admission_race_catchup_recovery_and_outcomes(tmp_path):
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
    assert len({run.id for run in runs}) == 1
    run = store.claim(now)
    store.update_phase(run.id, "fetch")
    store.recover()
    assert store.status().active.phase == "fetch"
    assert store.claim(now).id == run.id
    store.finish(run.id, "partial", now)
    assert store.status().last_success is None
    assert store.admit(now, slot) is None
    assert store.admit(now, slot - timedelta(days=1)) is None
    next_run = store.admit(now, slot + timedelta(minutes=30))
    assert next_run.id != run.id
    store.claim(now)
    store.finish(next_run.id, "success", now)
    assert store.status().last_success == now
    assert store.status().handled_slot == slot + timedelta(minutes=30)
    assert store.status().latest.id == next_run.id
    other = ScheduleStore(path, "other")
    timed_out = other.admit(now)
    other.claim(now)
    other.finish(timed_out.id, "timeout", now)
    assert other.status().latest.outcome == "timeout"
    assert other.status().last_success is None


def test_budget_exhaustion_is_a_distinct_outcome(tmp_path):
    from datetime import UTC, datetime

    from samsung_health_cloud.schedule_store import ScheduleStore

    store = ScheduleStore(tmp_path / "state.sqlite3")
    now = datetime.now(UTC)
    run = store.admit(now)
    store.claim(now)
    store.finish(run.id, "budget_exhausted", now)
    assert store.status().latest.outcome == "budget_exhausted"
    assert store.status().last_success is None


def test_empty_claim_does_not_wait_for_writer(tmp_path):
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

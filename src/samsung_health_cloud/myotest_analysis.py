"""Bounded calendar analysis of the shared Myotest projection."""

import sqlite3
import time

from .exceptions import SamsungHealthCloudError, UsageError
from .grouped_analysis import grouped_analysis
from .myotest_source import iter_myotest_workouts
from .projection_limits import DEADLINE_SECONDS, MAX_BYTES, MAX_DOCUMENTS, MAX_ROWS


def analyze_myotest(cache, *, field, data_type, unit, since_ms, until_ms, group_by, timezone):
    deadline = time.monotonic() + DEADLINE_SECONDS
    unreadable = documents = size = rows = 0

    def measurements():
        nonlocal unreadable, documents, size, rows
        db = sqlite3.connect(cache.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)

        def check_document(length):
            nonlocal documents, size
            if time.monotonic() >= deadline:
                raise SamsungHealthCloudError("SQL projection deadline exceeded")
            documents += 1
            size += length
            if documents > MAX_DOCUMENTS or size > MAX_BYTES:
                raise SamsungHealthCloudError("SQL projection input budget exceeded")

        def on_unreadable():
            nonlocal unreadable
            unreadable += 1

        try:
            db.execute("BEGIN")
            db.execute("SELECT count(*) FROM manifests").fetchone()
            for _, start, points in iter_myotest_workouts(
                db,
                since_ms=since_ms,
                until_ms=until_ms,
                check_document=check_document,
                on_unreadable=on_unreadable,
            ):
                if time.monotonic() >= deadline:
                    raise SamsungHealthCloudError("SQL projection deadline exceeded")
                for point in points:
                    if time.monotonic() >= deadline:
                        raise SamsungHealthCloudError("SQL projection deadline exceeded")
                    rows += 1
                    if rows > MAX_ROWS:
                        raise UsageError(f"SQL source exceeds the {MAX_ROWS} row limit")
                    if point.data_type == data_type:
                        yield start, point.normalized_value
        except sqlite3.OperationalError as exc:
            if time.monotonic() >= deadline:
                raise SamsungHealthCloudError("SQL projection deadline exceeded") from exc
            raise
        finally:
            db.close()

    buckets = grouped_analysis(
        measurements(),
        since_ms=since_ms,
        until_ms=until_ms,
        group_by=group_by,
        timezone=timezone,
        include_total=True,
    )
    if time.monotonic() >= deadline:
        raise SamsungHealthCloudError("SQL projection deadline exceeded")
    return {"field": field, "unit": unit, "buckets": buckets, "unreadable_records": unreadable}

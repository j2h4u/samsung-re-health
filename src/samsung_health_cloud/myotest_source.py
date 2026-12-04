"""Read candidate workouts for the shared Myotest projection."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from .measurement_values import is_epoch_millis
from .metric_forms import EXERCISE
from .myotest import MyotestPoint, MyotestSeries, project_myotest_workout
from .serialization import record_from_envelope

if TYPE_CHECKING:
    from .cache_snapshot import ProjectionSnapshot


def iter_myotest_workouts(
    snapshot: ProjectionSnapshot,
    *,
    since_ms: int,
    until_ms: int,
    check_document: Callable[[int], None],
    on_unreadable: Callable[[], None],
) -> Iterator[tuple[str, int, list[MyotestPoint], list[MyotestSeries], dict[str, object]]]:
    """Yield complete projections from an existing SQLite snapshot."""
    cursor = snapshot.document_candidates(
        EXERCISE, since_ms=since_ms, until_ms=until_ms, selection="myotest"
    )
    for document_id, size in cursor:
        check_document(size)
        envelope = snapshot.envelope_json(EXERCISE, document_id)
        try:
            record = record_from_envelope(envelope, error="Invalid workout")
            start_ms = record.get("start_time")
            if not is_epoch_millis(start_ms):
                raise ValueError("Invalid workout")
            if not since_ms <= start_ms <= until_ms:
                continue
            points, summaries = project_myotest_workout(record.get("additional_internal"))
        except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
            on_unreadable()
            continue
        yield document_id, start_ms, points, summaries, record

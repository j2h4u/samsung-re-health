"""Read candidate workouts for the shared Myotest projection."""

import json

from .measurement_values import is_epoch_millis
from .metric_forms import EXERCISE
from .myotest import project_myotest_workout


def iter_myotest_workouts(snapshot, *, since_ms, until_ms, check_document, on_unreadable):
    """Yield complete projections from an existing SQLite snapshot."""
    cursor = snapshot.document_candidates(
        EXERCISE, since_ms=since_ms, until_ms=until_ms, selection="myotest"
    )
    for document_id, size in cursor:
        check_document(size)
        envelope = snapshot.envelope_json(EXERCISE, document_id)
        try:
            record = json.loads(envelope).get("data")
            if not isinstance(record, dict) or not is_epoch_millis(record.get("start_time")):
                raise ValueError("Invalid workout")
            start_ms = record["start_time"]
            if not since_ms <= start_ms <= until_ms:
                continue
            points, summaries = project_myotest_workout(record.get("additional_internal"))
        except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
            on_unreadable()
            continue
        yield document_id, start_ms, points, summaries

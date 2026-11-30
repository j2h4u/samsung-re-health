"""Read candidate workouts for the shared Myotest projection."""

import json

from .metric_forms import EXERCISE, _instant
from .myotest import project_myotest_workout


def iter_myotest_workouts(db, *, since_ms, until_ms, check_document, on_unreadable):
    """Yield complete projections from an existing SQLite snapshot."""
    cursor = db.execute(
        """
        SELECT document_id, length(CAST(envelope_json AS BLOB))
        FROM documents
        WHERE manifest_id = ? AND start_time BETWEEN ? AND ?
          AND CASE WHEN json_valid(envelope_json) THEN
            CASE WHEN json_type(envelope_json, '$.data') = 'object' THEN
              COALESCE(json_type(envelope_json, '$.data.additional_internal'), 'null') != 'null'
            ELSE 1 END
          ELSE 1 END
        """,
        (EXERCISE, since_ms, until_ms),
    )
    for document_id, size in cursor:
        check_document(size)
        envelope = db.execute(
            "SELECT envelope_json FROM documents WHERE manifest_id = ? AND document_id = ?",
            (EXERCISE, document_id),
        ).fetchone()[0]
        try:
            record = json.loads(envelope).get("data")
            if not isinstance(record, dict) or not _instant(record.get("start_time")):
                raise ValueError("Invalid workout")
            start_ms = record["start_time"]
            if not since_ms <= start_ms <= until_ms:
                continue
            points, summaries = project_myotest_workout(record.get("additional_internal"))
        except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
            on_unreadable()
            continue
        yield document_id, start_ms, points, summaries

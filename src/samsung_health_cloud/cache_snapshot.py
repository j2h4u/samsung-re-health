"""Read-only cache snapshots for bounded measurement projections."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, cast

from .exceptions import SamsungHealthCloudError
from .metric_forms import SLEEP_COACHING_SESSION

Selection = Literal[
    "overlap",
    "start",
    "create",
    "all",
    "best_record_date",
    "cycle_date",
    "coaching_session_dates",
    "coaching_mission_dates",
    "myotest",
]

_CONDITIONS = {
    "overlap": "end_time >= ? AND start_time <= ?",
    "start": "start_time BETWEEN ? AND ?",
    "create": "create_time BETWEEN ? AND ?",
    "best_record_date": "json_valid(envelope_json) AND json_extract(envelope_json, '$.data.date') BETWEEN ? AND ?",
    "cycle_date": "json_valid(envelope_json) AND json_extract(envelope_json, '$.data.menstruation_start_date') BETWEEN ? AND ?",
    "coaching_session_dates": "json_valid(envelope_json) AND json_extract(envelope_json, '$.data.end_date') >= ? AND json_extract(envelope_json, '$.data.start_date') <= ?",
    # SLEEP_COACHING_SESSION is a fixed module constant; query values are bound.
    "coaching_mission_dates": f"""json_valid(envelope_json) AND EXISTS (
        SELECT 1 FROM documents AS session
        WHERE session.manifest_id = '{SLEEP_COACHING_SESSION}'
          AND session.document_id = json_extract(documents.envelope_json, '$.data.session_id')
          AND json_valid(session.envelope_json)
          AND json_extract(session.envelope_json, '$.data.end_date') >= ?
          AND json_extract(session.envelope_json, '$.data.start_date') <= ?
    )""",  # noqa: S608
    "myotest": """start_time BETWEEN ? AND ?
        AND CASE WHEN json_valid(envelope_json) THEN
          CASE WHEN json_type(envelope_json, '$.data') = 'object' THEN
            COALESCE(json_type(envelope_json, '$.data.additional_internal'), 'null') != 'null'
          ELSE 1 END
        ELSE 1 END""",
}


class ProjectionSnapshot:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def document_candidates(
        self, manifest_id: str, *, since_ms: int | str, until_ms: int | str, selection: Selection
    ) -> Iterator[tuple[str, int]]:
        sql = "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ?"
        params: tuple[str | int, ...] = (manifest_id,)
        if selection != "all":
            sql += " AND " + _CONDITIONS[selection]
            params += (since_ms, until_ms)
        return cast("Iterator[tuple[str, int]]", iter(self._db.execute(sql, params)))

    def envelope_json(self, manifest_id: str, document_id: str) -> str:
        return cast(
            "str",
            self._db.execute(
                "SELECT envelope_json FROM documents WHERE manifest_id = ? AND document_id = ?",
                (manifest_id, document_id),
            ).fetchone()[0],
        )

    def raw_candidates(
        self, manifest_id: str, *, since_ms: int, until_ms: int
    ) -> Iterator[tuple[str, int, object, object]]:
        return cast(
            "Iterator[tuple[str, int, object, object]]",
            iter(
                self._db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)), start_time, end_time "
                    "FROM documents WHERE manifest_id = ? AND "
                    "(start_time IS NULL OR end_time IS NULL OR (end_time >= ? AND start_time <= ?))",
                    (manifest_id, since_ms, until_ms),
                )
            ),
        )

    def session_bounds(self, manifest_id: str, document_id: str) -> tuple[object, object] | None:
        return cast(
            "tuple[object, object] | None",
            self._db.execute(
                "SELECT json_extract(envelope_json, '$.data.start_date'), "
                "json_extract(envelope_json, '$.data.end_date') FROM documents "
                "WHERE manifest_id = ? AND document_id = ? AND json_valid(envelope_json)",
                (manifest_id, document_id),
            ).fetchone(),
        )

    def has_document(self, manifest_id: str, document_id: str) -> bool:
        return bool(
            cast(
                "object",
                self._db.execute(
                    "SELECT 1 FROM documents WHERE manifest_id = ? AND document_id = ?",
                    (manifest_id, document_id),
                ).fetchone(),
            )
        )


@contextmanager
def projection_snapshot(
    path: Path, *, deadline: float, timeout: float
) -> Iterator[ProjectionSnapshot]:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    try:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.execute("BEGIN")
        db.execute("SELECT count(*) FROM manifests").fetchone()
        yield ProjectionSnapshot(db)
    except sqlite3.OperationalError as exc:
        if time.monotonic() >= deadline:
            raise SamsungHealthCloudError("SQL projection deadline exceeded") from exc
        raise
    finally:
        db.close()

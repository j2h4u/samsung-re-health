"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .cache import HealthCache
from .exceptions import SamsungHealthCloudError
from .grouped_analysis import utc_date_bounds
from .metric_discovery import (
    load_registry,
)
from .metric_forms import (
    AGES,
    ALERTED_HEART_RATE,
    EXERCISE,
    SLEEP_COACHING_SESSION,
    STRESS,
)
from .metric_scales import STRESS_VARIANT
from .myotest_source import iter_myotest_workouts
from .projection_limits import MAX_BYTES, MAX_DOCUMENTS
from .samsung_field_dictionary import MYOTEST_OVERALL, MYOTEST_SCORE
from .scale_catalog import catalog_rows, category_values, scale_id, scales
from .sql_projection import _opaque, document_references, project_record
from .sql_schema import SqlDataset, build_sql_datasets

_DOCUMENT_TIME_FILTERS = {
    "best_records": "json_extract(envelope_json, '$.data.date') BETWEEN ? AND ?",
    "cycle_predictions": "json_extract(envelope_json, '$.data.menstruation_start_date') BETWEEN ? AND ?",
    "sleep_coaching_sessions": (
        "json_extract(envelope_json, '$.data.end_date') >= ?"
        " AND json_extract(envelope_json, '$.data.start_date') <= ?"
    ),
    "sleep_coaching_missions": f"""
        EXISTS (
            SELECT 1 FROM documents AS session
            WHERE session.manifest_id = '{SLEEP_COACHING_SESSION}'
              AND session.document_id = json_extract(documents.envelope_json, '$.data.session_id')
              AND json_valid(session.envelope_json)
              AND json_extract(session.envelope_json, '$.data.end_date') >= ?
              AND json_extract(session.envelope_json, '$.data.start_date') <= ?
        )
    """,
}


def sql_datasets(cache: HealthCache, cache_path: Path, *, manifest_id: str | None = None):
    schemas, _ = load_registry(cache_path)
    names = {item.manifest_id for item in cache.load()}
    return build_sql_datasets(schemas, names, manifest_id=manifest_id)


@contextmanager
def dataset_rows(
    cache: HealthCache,
    datasets: tuple[SqlDataset, ...],
    *,
    since_ms: int,
    until_ms: int,
    timezone: ZoneInfo,
    deadline: float,
    unreadable: dict[str, int],
    ages_dataset: SqlDataset | None = None,
):
    """Stream selected tables from one read-only snapshot, within shared input budgets."""
    db = sqlite3.connect(
        cache.path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=max(0, min(1, deadline - time.monotonic())),
    )
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        db.execute("BEGIN")
        db.execute("SELECT count(*) FROM manifests").fetchone()
        count = size = 0

        def check_document(length):
            nonlocal count, size
            if time.monotonic() >= deadline:
                raise SamsungHealthCloudError("SQL projection deadline exceeded")
            count += 1
            size += length
            if count > MAX_DOCUMENTS or size > MAX_BYTES:
                raise SamsungHealthCloudError("SQL projection input budget exceeded")

        registered = scales()
        identifiers = {
            key: scale_id(key, scale) for key, scale in registered.items() if key != (AGES, "score")
        }

        def classify(key, value, version=None):
            return category_values(
                key, registered[key], value, version, identifier=identifiers[key]
            )

        variants = (
            {STRESS_VARIANT.scale_id: STRESS_VARIANT}
            if STRESS in {d.manifest_id for d in datasets}
            or any(d.name == "metric_scale_categories" for d in datasets)
            else {}
        )

        def raw_rows(dataset):
            start, end = (
                utc_date_bounds(since_ms, until_ms, timezone)
                if dataset.time_axis in ("utc_date", "utc_midnight_date")
                else (since_ms, until_ms)
            )
            if dataset.name in ("running_dynamics_points", "running_dynamics_ratings"):

                def on_unreadable():
                    unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1

                for document_id, start_time, points, ratings in iter_myotest_workouts(
                    db,
                    since_ms=start,
                    until_ms=end,
                    check_document=check_document,
                    on_unreadable=on_unreadable,
                ):
                    record_id = _opaque(dataset.manifest_id, document_id)
                    try:
                        day = datetime.fromtimestamp(start_time / 1000, timezone).date().isoformat()
                    except (ValueError, OverflowError, OSError):
                        on_unreadable()
                        continue
                    for row in points if dataset.name == "running_dynamics_points" else ratings:
                        key = (
                            EXERCISE,
                            MYOTEST_SCORE if dataset.name.endswith("points") else MYOTEST_OVERALL,
                        )
                        value = row.score if dataset.name.endswith("points") else row.overall_score
                        _, _, sid, code = classify(key, value, row.source_version)
                        yield (record_id, start_time, day, record_id, *row, sid, code)
                return
            if dataset.manifest_id == ALERTED_HEART_RATE and dataset.forms:
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ?",
                    (dataset.manifest_id,),
                )
            elif condition := _DOCUMENT_TIME_FILTERS.get(dataset.name):
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND json_valid(envelope_json) AND "
                    + condition,
                    (dataset.manifest_id, start, end),
                )
            elif dataset.name == "com_samsung_shealth_exercise_route_scalars":
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND create_time BETWEEN ? AND ?",
                    (dataset.manifest_id, start, end),
                )
            elif dataset.name in ("exercise_photos", "mood_entries"):
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND start_time BETWEEN ? AND ?",
                    (dataset.manifest_id, start, end),
                )
            else:
                cursor = db.execute(
                    "SELECT document_id, length(CAST(envelope_json AS BLOB)) FROM documents WHERE manifest_id = ? AND end_time >= ? AND start_time <= ?",
                    (dataset.manifest_id, start, end),
                )
            for document_id, length in cursor:
                check_document(length)
                key = (dataset.manifest_id, document_id)
                envelope = db.execute(
                    "SELECT envelope_json FROM documents WHERE manifest_id = ? AND document_id = ?",
                    key,
                ).fetchone()[0]
                try:
                    record = json.loads(envelope).get("data")
                    if not isinstance(record, dict):
                        raise ValueError("Invalid record")
                    record_id = _opaque(dataset.manifest_id, document_id)
                    session_id, exercise_id = document_references(
                        dataset, record, start, end, timezone
                    )
                    session_bounds = None
                    exercise_linked = False
                    if session_id is not None:
                        session_bounds = db.execute(
                            "SELECT json_extract(envelope_json, '$.data.start_date'), "
                            "json_extract(envelope_json, '$.data.end_date') FROM documents "
                            "WHERE manifest_id = ? AND document_id = ? AND json_valid(envelope_json)",
                            (SLEEP_COACHING_SESSION, session_id),
                        ).fetchone()
                    if exercise_id is not None:
                        exercise_linked = bool(
                            db.execute(
                                "SELECT 1 FROM documents WHERE manifest_id = ? AND document_id = ?",
                                (EXERCISE, exercise_id),
                            ).fetchone()
                        )
                    for row, variant in project_record(
                        dataset,
                        record,
                        record_id,
                        since_ms,
                        until_ms,
                        start,
                        end,
                        timezone,
                        registered,
                        classify,
                        session_bounds=session_bounds,
                        exercise_linked=exercise_linked,
                    ):
                        if variant is not None:
                            variants[variant.scale_id] = variant
                        yield row
                except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
                    unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1

        ages_name = "com_samsung_health_advanced_glycation_endproduct_scalars"
        age_dataset = next((d for d in datasets if d.name == ages_name), None)
        if age_dataset is None and any(d.name == "metric_scale_categories" for d in datasets):
            age_dataset = ages_dataset
        age_rows = None

        def prepare_ages():
            nonlocal age_rows
            if age_rows is None:
                age_rows = list(raw_rows(age_dataset)) if age_dataset else []

        def rows(dataset):
            if dataset.name == "metric_scale_categories":
                prepare_ages()
                return iter(
                    [
                        *catalog_rows(),
                        *(
                            (*row, None)
                            for variant in variants.values()
                            if variant is not STRESS_VARIANT
                            for row in variant.rows()
                        ),
                    ]
                )
            if dataset.name == ages_name and any(
                d.name == "metric_scale_categories" for d in datasets
            ):
                prepare_ages()
                return iter(age_rows)
            return raw_rows(dataset)

        yield {dataset.name: rows(dataset) for dataset in datasets}
    except sqlite3.OperationalError as exc:
        if time.monotonic() >= deadline:
            raise SamsungHealthCloudError("SQL projection deadline exceeded") from exc
        raise
    finally:
        db.close()

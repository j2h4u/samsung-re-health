"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .cache import HealthCache
from .exceptions import SamsungHealthCloudError
from .grouped_analysis import utc_date_bounds
from .metric_definitions import load_registry
from .metric_forms import (
    AGES,
    EXERCISE,
    SLEEP_COACHING_SESSION,
    STRESS,
)
from .metric_scales import STRESS_VARIANT
from .myotest_source import iter_myotest_workouts
from .projection_limits import MAX_BYTES, MAX_DOCUMENTS
from .record_output import project_sql_record
from .samsung_field_dictionary import MYOTEST_OVERALL, MYOTEST_SCORE
from .scale_catalog import catalog_rows, category_values, scale_id, scales
from .sql_projection import document_references, opaque_id, project_record
from .sql_schema import SqlDataset, build_sql_datasets

_DOCUMENT_SELECTIONS = {
    "exercise_hr_zone_settings": "start",
    "best_records": "best_record_date",
    "cycle_predictions": "cycle_date",
    "sleep_coaching_sessions": "coaching_session_dates",
    "sleep_coaching_missions": "coaching_mission_dates",
    "com_samsung_shealth_exercise_route_scalars": "create",
    "exercise_photos": "start",
    "mood_entries": "start",
}


def sql_datasets(cache: HealthCache, cache_path: Path, *, manifest_id: str | None = None):
    schemas, _ = load_registry(cache_path)
    names = cache.known_manifest_ids()
    return build_sql_datasets(schemas, names, manifest_id=manifest_id)


def _candidate_documents(snapshot, dataset, start, end):
    selection = (
        "all"
        if dataset.forms and dataset.forms[0].scan_all
        else _DOCUMENT_SELECTIONS.get(dataset.name, "overlap")
    )
    return snapshot.document_candidates(
        dataset.manifest_id, since_ms=start, until_ms=end, selection=selection
    )


def _document_links(snapshot, dataset, record, start, end, timezone):
    session_id, exercise_id = document_references(dataset, record, start, end, timezone)
    session_bounds = (
        snapshot.session_bounds(SLEEP_COACHING_SESSION, session_id)
        if session_id is not None
        else None
    )
    exercise_linked = (
        snapshot.has_document(EXERCISE, exercise_id) if exercise_id is not None else False
    )
    return session_bounds, exercise_linked


def _myotest_rows(snapshot, dataset, start, end, timezone, check_document, on_unreadable, classify):
    for document_id, start_time, points, ratings in iter_myotest_workouts(
        snapshot,
        since_ms=start,
        until_ms=end,
        check_document=check_document,
        on_unreadable=on_unreadable,
    ):
        record_id = opaque_id(dataset.manifest_id, document_id)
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
    with cache.projection_snapshot(
        deadline=deadline, timeout=max(0, min(1, deadline - time.monotonic()))
    ) as snapshot:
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
            if dataset.source == "raw_record":
                for document_id, length, source_start, source_end in snapshot.raw_candidates(
                    dataset.manifest_id, since_ms=start, until_ms=end
                ):
                    check_document(length)
                    try:
                        record = json.loads(
                            snapshot.envelope_json(dataset.manifest_id, document_id)
                        ).get("data")
                        if not isinstance(record, dict):
                            raise ValueError("Invalid record")
                        yield (
                            opaque_id(dataset.manifest_id, document_id),
                            source_start,
                            source_end,
                            json.dumps(
                                project_sql_record(record, binary_fields=dataset.binary_fields),
                                ensure_ascii=False,
                            ),
                        )
                    except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
                        unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1
                return
            if dataset.name in ("running_dynamics_points", "running_dynamics_ratings"):

                def on_unreadable():
                    unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1

                yield from _myotest_rows(
                    snapshot,
                    dataset,
                    start,
                    end,
                    timezone,
                    check_document,
                    on_unreadable,
                    classify,
                )
                return
            cursor = _candidate_documents(snapshot, dataset, start, end)
            for document_id, length in cursor:
                check_document(length)
                envelope = snapshot.envelope_json(dataset.manifest_id, document_id)
                try:
                    record = json.loads(envelope).get("data")
                    if not isinstance(record, dict):
                        raise ValueError("Invalid record")
                    record_id = opaque_id(dataset.manifest_id, document_id)
                    session_bounds, exercise_linked = _document_links(
                        snapshot, dataset, record, start, end, timezone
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

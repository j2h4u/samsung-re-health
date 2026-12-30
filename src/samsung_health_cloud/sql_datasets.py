"""Bounded, privacy-preserving tabular projections of cached measurements."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache as memoize
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .cache import HealthCache
from .device_sources import DEVICE_PROFILE, profile_models, source_columns
from .grouped_analysis import utc_date_bounds
from .metric_definitions import load_registry
from .metric_forms import (
    EXERCISE,
    SLEEP_COACHING_SESSION,
    STRESS,
)
from .metric_scales import STRESS_VARIANT, Variant
from .myotest_source import iter_myotest_workouts
from .projection_limits import MAX_BYTES, MAX_DOCUMENTS, document_budget
from .record_output import project_sql_record
from .samsung_field_dictionary import MYOTEST_OVERALL, MYOTEST_SCORE, AgesScale
from .scale_catalog import catalog_rows, category_values, scale_id, scales
from .serialization import record_from_envelope
from .sql_projection import ProjectionContext, document_references, opaque_id, project_record
from .sql_schema import SqlDataset, build_sql_datasets

if TYPE_CHECKING:
    from .cache_snapshot import ProjectionSnapshot, Selection

_DOCUMENT_SELECTIONS: dict[str, Selection] = {
    "exercise_hr_zone_settings": "start",
    "best_records": "best_record_date",
    "cycle_predictions": "cycle_date",
    "sleep_coaching_sessions": "coaching_session_dates",
    "sleep_coaching_missions": "coaching_mission_dates",
    "com_samsung_shealth_exercise_route_scalars": "create",
    "exercise_photos": "start",
    "mood_entries": "start",
}


def sql_datasets(
    cache: HealthCache, cache_path: Path, *, manifest_id: str | None = None
) -> dict[str, SqlDataset]:
    schemas, _ = load_registry(cache_path)
    names = cache.known_manifest_ids()
    return build_sql_datasets(schemas, names, manifest_id=manifest_id)


def _candidate_documents(
    snapshot: ProjectionSnapshot, dataset: SqlDataset, start: int, end: int
) -> Iterator[tuple[str, int]]:
    selection = (
        "all"
        if dataset.forms and dataset.forms[0].scan_all
        else _DOCUMENT_SELECTIONS.get(dataset.name, "overlap")
    )
    return snapshot.document_candidates(
        dataset.manifest_id, since_ms=start, until_ms=end, selection=selection
    )


def _document_links(
    snapshot: ProjectionSnapshot,
    dataset: SqlDataset,
    record: dict[str, object],
    window: tuple[int, int],
    timezone: ZoneInfo,
) -> tuple[tuple[object, object] | None, bool]:
    start, end = window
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


def _myotest_rows(
    snapshot: ProjectionSnapshot,
    dataset: SqlDataset,
    context: ProjectionContext,
    check_document: Callable[[int], None],
    on_unreadable: Callable[[], None],
) -> Iterator[tuple[object, ...]]:
    for document_id, start_time, points, ratings, record in iter_myotest_workouts(
        snapshot,
        since_ms=context.start,
        until_ms=context.end,
        check_document=check_document,
        on_unreadable=on_unreadable,
    ):
        record_id = opaque_id(dataset.manifest_id, document_id)
        try:
            day = datetime.fromtimestamp(start_time / 1000, context.timezone).date().isoformat()
        except (ValueError, OverflowError, OSError):
            on_unreadable()
            continue
        if dataset.name == "running_dynamics_points":
            scored = ((row, row.score) for row in points)
        else:
            scored = ((row, row.overall_score) for row in ratings)
        source = source_columns(record, context.device_models)
        for row, value in scored:
            key = (
                EXERCISE,
                MYOTEST_SCORE if dataset.name.endswith("points") else MYOTEST_OVERALL,
            )
            _, _, sid, code = context.classify(key, value, row.source_version)
            yield (record_id, start_time, day, record_id, *row, sid, code, *source)


def _needs_stress_variant(datasets: tuple[SqlDataset, ...]) -> bool:
    return STRESS in {dataset.manifest_id for dataset in datasets} or any(
        dataset.name == "metric_scale_categories" for dataset in datasets
    )


def _ages_dataset(
    datasets: tuple[SqlDataset, ...], fallback: SqlDataset | None
) -> SqlDataset | None:
    selected = next(
        (
            dataset
            for dataset in datasets
            if dataset.name == "com_samsung_health_advanced_glycation_endproduct_scalars"
        ),
        None,
    )
    if selected is None and any(dataset.name == "metric_scale_categories" for dataset in datasets):
        return fallback
    return selected


def _raw_payload(
    dataset: SqlDataset, record: dict[str, object], source_model: str | None
) -> dict[str, object]:
    if dataset.manifest_id == DEVICE_PROFILE:
        return {
            **{
                field: record[field]
                for field in ("device_group", "device_type")
                if type(record.get(field)) is int
            },
            "model": source_model,
        }
    return project_sql_record(record, binary_fields=dataset.binary_fields)


def _raw_records(
    snapshot: ProjectionSnapshot,
    dataset: SqlDataset,
    context: ProjectionContext,
    check_document: Callable[[int], None],
    unreadable: dict[str, int],
) -> Iterator[tuple[object, ...]]:
    for document_id, length, source_start, source_end in snapshot.raw_candidates(
        dataset.manifest_id, since_ms=context.start, until_ms=context.end
    ):
        check_document(length)
        try:
            record = record_from_envelope(
                snapshot.envelope_json(dataset.manifest_id, document_id), error="Invalid record"
            )
            source = source_columns(record, context.device_models)
            yield (
                opaque_id(dataset.manifest_id, document_id),
                source_start,
                source_end,
                json.dumps(
                    _raw_payload(dataset, record, source[-1]),
                    ensure_ascii=False,
                ),
                *source,
            )
        except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
            unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1


def _projected_records(
    snapshot: ProjectionSnapshot,
    dataset: SqlDataset,
    context: ProjectionContext,
    check_document: Callable[[int], None],
    outcomes: tuple[dict[str, int], dict[str, Variant]],
) -> Iterator[tuple[object, ...]]:
    unreadable, variants = outcomes
    for document_id, length in _candidate_documents(snapshot, dataset, context.start, context.end):
        check_document(length)
        envelope = snapshot.envelope_json(dataset.manifest_id, document_id)
        try:
            record = record_from_envelope(envelope, error="Invalid record")
            record_id = opaque_id(dataset.manifest_id, document_id)
            session_bounds, exercise_linked = _document_links(
                snapshot, dataset, record, (context.start, context.end), context.timezone
            )
            source = source_columns(record, context.device_models)
            for row, variant in project_record(
                dataset,
                record,
                record_id,
                replace(context, session_bounds=session_bounds, exercise_linked=exercise_linked),
            ):
                if variant is not None:
                    variants[variant.scale_id] = variant
                yield (*row, *source)
        except (ValueError, AttributeError, RecursionError, OverflowError, OSError):
            unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1


def _cloud_profiles(
    snapshot: ProjectionSnapshot, check_document: Callable[[int], None]
) -> Iterator[dict[str, object]]:
    for identifier, size in snapshot.document_candidates(
        DEVICE_PROFILE, since_ms=0, until_ms=0, selection="all"
    ):
        check_document(size)
        try:
            envelope = snapshot.envelope_json(DEVICE_PROFILE, identifier)
            yield record_from_envelope(envelope, error="Invalid device profile")
        except ValueError:
            continue


@dataclass(frozen=True)
class DatasetRowsOptions:
    since_ms: int
    until_ms: int
    timezone: ZoneInfo
    deadline: float
    unreadable: dict[str, int]
    ages_dataset: SqlDataset | None = None


@contextmanager
def dataset_rows(
    cache: HealthCache,
    datasets: tuple[SqlDataset, ...],
    options: DatasetRowsOptions,
) -> Iterator[dict[str, Iterator[tuple[object, ...]]]]:
    """Stream selected tables from one read-only snapshot, within shared input budgets."""
    since_ms, until_ms, timezone = options.since_ms, options.until_ms, options.timezone
    deadline, unreadable = options.deadline, options.unreadable
    with cache.projection_snapshot(
        deadline=deadline, timeout=max(0, min(1, deadline - time.monotonic()))
    ) as snapshot:
        check_document = document_budget(
            deadline=deadline, max_documents=MAX_DOCUMENTS, max_bytes=MAX_BYTES
        )

        registered = {
            key: scale for key, scale in scales().items() if not isinstance(scale, AgesScale)
        }
        identifiers = {key: scale_id(key, scale) for key, scale in registered.items()}

        def classify(
            key: tuple[str, str], value: object, version: int | None = None
        ) -> tuple[str | None, str, str, str | None]:
            return category_values(
                key, registered[key], value, version, identifier=identifiers[key]
            )

        variants = (
            {STRESS_VARIANT.scale_id: STRESS_VARIANT} if _needs_stress_variant(datasets) else {}
        )

        device_models = profile_models(_cloud_profiles(snapshot, check_document))

        def raw_rows(dataset: SqlDataset) -> Iterator[tuple[object, ...]]:
            start, end = (
                utc_date_bounds(since_ms, until_ms, timezone)
                if dataset.time_axis in ("utc_date", "utc_midnight_date")
                else (since_ms, until_ms)
            )
            context = ProjectionContext(
                since_ms,
                until_ms,
                start,
                end,
                timezone,
                registered,
                classify,
                device_models=device_models,
            )
            if dataset.source == "raw_record":
                yield from _raw_records(snapshot, dataset, context, check_document, unreadable)
                return
            if dataset.name in ("running_dynamics_points", "running_dynamics_ratings"):

                def on_unreadable() -> None:
                    unreadable[dataset.name] = unreadable.get(dataset.name, 0) + 1

                yield from _myotest_rows(
                    snapshot,
                    dataset,
                    context,
                    check_document,
                    on_unreadable,
                )
                return
            yield from _projected_records(
                snapshot, dataset, context, check_document, (unreadable, variants)
            )

        ages_name = "com_samsung_health_advanced_glycation_endproduct_scalars"
        age_dataset = _ages_dataset(datasets, options.ages_dataset)

        @memoize
        def prepare_ages() -> list[tuple[object, ...]]:
            return list(raw_rows(age_dataset)) if age_dataset else []

        def rows(dataset: SqlDataset) -> Iterator[tuple[object, ...]]:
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
                return iter(prepare_ages())
            return raw_rows(dataset)

        yield {dataset.name: rows(dataset) for dataset in datasets}

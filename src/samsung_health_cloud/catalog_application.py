"""Application operations for the published metric catalog."""

from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from .analysis_engine import MAX_MS, HealthAnalysisEngine
from .cache import HealthCache
from .catalog import ManifestInfo
from .exceptions import SamsungHealthCloudError, UsageError
from .metric_definitions import Registry, load_registry
from .metric_discovery import (
    SearchSources,
    _field_presence,
    field_detail,
    group_for,
    group_names,
    measurement_forms,
    normalize,
    overview,
    search,
)
from .metric_forms import EXERCISE
from .samsung_field_dictionary import MYOTEST_OVERALL, MYOTEST_SCORE
from .scale_catalog import scales
from .semantics import field_semantics
from .universal import resolve_manifest

_MAX_DISCOVERY_PARAMETER_LENGTH = 255


@dataclass(frozen=True, slots=True)
class DiscoveryRequest:
    manifest_id: str | None = None
    group: str | None = None
    query: str | None = None
    field: str | None = None
    limit: int = 50
    offset: int = 0


_DEFAULT_DISCOVERY_REQUEST = DiscoveryRequest()


class _FieldCoverage(TypedDict):
    manifest_id: str
    observed_fields: int
    officially_documented_fields: int
    official_schema_convention_fields: int
    apk_documented_fields: int
    open_source_documented_fields: int
    raw_fallback_fields: int
    ignored_fields: int


def catalog_types(
    manifests: list[ManifestInfo], query: str | None = None, *, resolve: bool = False
) -> list[ManifestInfo]:
    if not query:
        return sorted(manifests, key=lambda item: item.manifest_id) if resolve else manifests
    if resolve:
        try:
            return [resolve_manifest(manifests, query)]
        except SamsungHealthCloudError:
            pass
    matches = [item for item in manifests if query.lower() in item.manifest_id.lower()]
    return sorted(matches, key=lambda item: item.manifest_id) if resolve else matches


def inventory(
    cache: HealthCache,
    manifest_id: str | None = None,
    *,
    manifests: list[ManifestInfo] | None = None,
):
    if manifest_id:
        manifests = cache.load() if manifests is None else manifests
        return cache.manifest_inventory(resolve_manifest(manifests, manifest_id).manifest_id)
    return cache.global_inventory()


def discovery_inventory(
    cache: HealthCache,
    cache_path: Path,
    allow_records: bool,
    request: DiscoveryRequest = _DEFAULT_DISCOVERY_REQUEST,
):
    manifest_id, group, query, field = (
        request.manifest_id,
        request.group,
        request.query,
        request.field,
    )
    with cache.publication_lock():
        if any(value is not None for value in (group, query, field)):
            return discover(cache, cache_path, allow_records, request)
        if manifest_id:
            return _inventory_detail(cache, cache_path, allow_records, manifest_id)
        result = cast("dict[str, object]", inventory(cache, manifest_id))
        result["discovery"] = discover(cache, cache_path, allow_records)
        return result


def _inventory_detail(
    cache: HealthCache, cache_path: Path, allow_records: bool, manifest_id: str
) -> dict[str, object]:
    schemas, _ = load_registry(cache_path)
    if manifest_id in schemas:
        result = cache.manifest_inventory(manifest_id)
    else:
        try:
            result = cast("dict[str, object]", inventory(cache, manifest_id))
        except SamsungHealthCloudError:
            if not (allow_records and cache.total_records(manifest_id)):
                raise
            result = cache.manifest_inventory(manifest_id)
    name = cast("str", result["manifest_id"])
    if name in schemas:
        schema = schemas[name]
        result.update(
            group=group_for(name),
            schema_revision=schema.get("schema_revision"),
            manifest_version=schema.get("manifest_version"),
            declared_fields=[".".join(field.get("path", [])) for field in schema.get("fields", [])],
        )
    result["measurement_forms"] = measurement_forms(name, allow_records, schemas)
    if allow_records:
        from .sql_datasets import sql_datasets

        result["sql_tables"] = [
            dataset.describe()
            for dataset in sql_datasets(cache, cache_path, manifest_id=name).values()
        ]
    return result


def _validate_discovery_mode(
    group: str | None, query: str | None, manifest_id: str | None, field: str | None
) -> None:
    if field and not manifest_id:
        raise UsageError("field requires manifest_id")
    if sum(x is not None for x in (group, query, field)) > 1 or (
        manifest_id and (group is not None or query is not None)
    ):
        raise UsageError("choose one discovery mode")


def _validate_discovery(
    group: str | None, query: str | None, manifest_id: str | None, field: str | None
) -> None:
    if any(value is not None and not value.strip() for value in (group, query, field)):
        raise UsageError("discovery parameters cannot be blank")
    _validate_discovery_mode(group, query, manifest_id, field)
    if any(len(x) > _MAX_DISCOVERY_PARAMETER_LENGTH for x in (group, query, field) if x):
        raise UsageError("discovery parameter is too long")


def discover(
    cache: HealthCache,
    cache_path: Path,
    allow_records: bool,
    request: DiscoveryRequest = _DEFAULT_DISCOVERY_REQUEST,
):
    manifest_id, group, query, field = (
        request.manifest_id,
        request.group,
        request.query,
        request.field,
    )
    schemas, status = load_registry(cache_path)
    _validate_discovery(group, query, manifest_id, field)
    if query is not None:
        try:
            local = {item.manifest_id for item in cache.load()}
        except SamsungHealthCloudError:
            local = set[str]()
        return search(
            schemas,
            status,
            query,
            (request.limit, request.offset),
            SearchSources(
                frozenset(local),
                frozenset(cache.known_manifest_ids()) if allow_records else frozenset(),
            ),
        )
    if group:
        return _discover_group(schemas, status, group)
    if field:
        return _discover_field(cache, cache_path, allow_records, schemas, request)
    stored = cache.manifests_with_records()
    result = overview(schemas, status, stored)
    if allow_records and (without_schema := stored - schemas.keys()):
        result["stored_without_schema"] = sorted(without_schema)
    return result


def _discover_group(schemas: Registry, status: str, group: str) -> dict[str, object]:
    selected = next((name for name in group_names() if normalize(name) == normalize(group)), None)
    if selected is None:
        raise UsageError("unknown metric group")
    return {
        "group": selected,
        "types": sorted(name for name in schemas if group_for(name) == selected),
        "registry": status,
    }


def _discover_field(
    cache: HealthCache,
    cache_path: Path,
    allow_records: bool,
    schemas: Registry,
    request: DiscoveryRequest,
):
    manifest_id = cast("str", request.manifest_id)
    field = cast("str", request.field)
    present, selectable = _field_presence(cache, schemas, manifest_id, field)
    active = manifest_id in {item.manifest_id for item in cache.load()}
    detail = field_detail(
        schemas,
        manifest_id,
        field,
        (present, cache.total_records(manifest_id) > 0, allow_records, active, selectable),
    )
    if active and allow_records and (manifest_id, field) in scales():
        _add_field_sql(cache, cache_path, manifest_id, field, detail)
    return detail


def _add_field_sql(
    cache: HealthCache,
    cache_path: Path,
    manifest_id: str,
    field: str,
    detail: dict[str, object],
) -> None:
    from .sql_datasets import sql_datasets

    for dataset in sql_datasets(cache, cache_path, manifest_id=manifest_id).values():
        for column in dataset.columns:
            if column.source_path == field and column.category_part == "scale_id":
                prefix = column.name.removesuffix("_scale_id")
                detail["sql"] = {
                    "table": dataset.name,
                    "column": prefix,
                    "category_column": prefix + "_category",
                    "status_column": prefix + "_status",
                    "scale_id_column": column.name,
                    "category_code_column": prefix + "_category_code",
                    "category_table": "metric_scale_categories",
                }
                break
    if (manifest_id, field) in ((EXERCISE, MYOTEST_SCORE), (EXERCISE, MYOTEST_OVERALL)):
        point = field == MYOTEST_SCORE
        prefix = "score" if point else "overall_score"
        category = "score" if point else "overall"
        detail["sql"] = {
            "table": "running_dynamics_points" if point else "running_dynamics_ratings",
            "column": prefix,
            "category_column": category + "_category",
            "status_column": category + "_status",
            "scale_id_column": prefix + "_scale_id",
            "category_code_column": prefix + "_category_code",
            "category_table": "metric_scale_categories",
        }


def schema_report(
    cache: HealthCache, manifests: list[ManifestInfo], query: str | None
) -> dict[str, object]:
    if query:
        manifest = resolve_manifest(manifests, query)
        result = HealthAnalysisEngine(cache).generic(manifest.manifest_id, 0, MAX_MS)
        result["schema_revision"] = manifest.schema_revision
        return result
    observed = official_count = convention_count = apk_count = open_source_count = (
        manifests_with_records
    ) = 0
    per_manifest: list[_FieldCoverage] = []
    for manifest in manifests:
        inventory = cache.manifest_inventory(manifest.manifest_id)
        fields = cast("list[str]", inventory["fields"])
        if not fields:
            continue
        manifests_with_records += 1
        coverage = _manifest_field_coverage(manifest.manifest_id, fields)
        observed += coverage["observed_fields"]
        official_count += coverage["officially_documented_fields"]
        convention_count += coverage["official_schema_convention_fields"]
        apk_count += coverage["apk_documented_fields"]
        open_source_count += coverage["open_source_documented_fields"]
        per_manifest.append(coverage)
    raw_count = observed - official_count - convention_count - apk_count - open_source_count
    return {
        "catalog_manifests": len(manifests),
        "manifests_with_records": manifests_with_records,
        "observed_manifest_fields": observed,
        "officially_documented_manifest_fields": official_count,
        "official_schema_convention_manifest_fields": convention_count,
        "apk_documented_manifest_fields": apk_count,
        "open_source_documented_manifest_fields": open_source_count,
        "raw_fallback_manifest_fields": raw_count,
        "ignored_fields": 0,
        "coverage_percent": 100.0,
        "fallback_guarantee": "Every undocumented field is retained under its raw name and receives type-aware neutral statistics.",
        "manifests": per_manifest,
    }


def _manifest_field_coverage(manifest_id: str, fields: list[str]) -> _FieldCoverage:
    statuses = [
        (field_semantics(manifest_id, field) or {"provenance": {"status": "raw_observed"}})[
            "provenance"
        ]["status"]
        for field in fields
    ]
    return {
        "manifest_id": manifest_id,
        "observed_fields": len(fields),
        "officially_documented_fields": statuses.count("official_documentation"),
        "official_schema_convention_fields": statuses.count("official_schema_convention"),
        "apk_documented_fields": statuses.count("apk_decompiled"),
        "open_source_documented_fields": statuses.count("open_source"),
        "raw_fallback_fields": statuses.count("raw_observed"),
        "ignored_fields": 0,
    }

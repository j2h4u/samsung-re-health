from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict, cast

from .cache import HealthCache
from .catalog_application import catalog_types
from .config import HealthConfig
from .exceptions import UsageError
from .filters import parse_instant_ms, parse_until_ms
from .metric_definitions import Registry, field_selection_policy, load_registry
from .record_output import project_numeric_fields, redact_raw_records
from .universal import resolve_manifest

if TYPE_CHECKING:
    from .models import ManifestInfo

_MAX_RECORDS = 10_000
_MAX_FIELDS = 50


class CachedRecordSelection(TypedDict):
    since_ms: int
    until_ms: int
    limit: int
    offset: int
    envelope: bool


class DataSelection(TypedDict, total=False):
    since: str | None
    until: str | None
    limit: int
    offset: int
    envelope: bool


class RecordSelection(TypedDict):
    since: str | None
    until: str | None
    limit: int
    offset: int
    field: str | None
    fields: list[str] | None


def _validate_pagination(limit: int, offset: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > _MAX_RECORDS:
        raise UsageError("limit must be an integer between 1 and 10000")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise UsageError("offset must be a non-negative integer")


def _validate_fields(selected: list[str]) -> None:
    if (
        not isinstance(selected, list)
        or not 1 <= len(selected) <= _MAX_FIELDS
        or any(not isinstance(item, str) for item in selected)
        or len(set(selected)) != len(selected)
    ):
        raise UsageError("fields must contain 1 to 50 distinct field names")


# The CLI uses this keyword interface for bounded reads.
def cached_records(
    cache: HealthCache, manifest_id: str, selection: CachedRecordSelection
) -> list[dict[str, object]]:
    since_ms, until_ms = selection["since_ms"], selection["until_ms"]
    limit, offset, envelope = selection["limit"], selection["offset"], selection["envelope"]
    reader = cache.envelopes if envelope else cache.records
    return reader(manifest_id, since_ms=since_ms, until_ms=until_ms, limit=limit, offset=offset)


# The local SDK forwards these established selection options.
def select_data(
    cache: HealthCache, config: HealthConfig, manifest_id: str, selection: DataSelection
) -> list[dict[str, object]]:
    since, until = selection.get("since"), selection.get("until")
    limit, offset = selection.get("limit", 100), selection.get("offset", 0)
    envelope = selection.get("envelope", False)
    _validate_pagination(limit, offset)

    manifests = cache.load()
    resolved = resolve_manifest(manifests, manifest_id)

    tz_str = str(config.timezone)
    since_ms = parse_instant_ms(since, timezone=tz_str) if since else None
    until_ms = parse_until_ms(until, timezone=tz_str) if until else None

    if since_ms is not None and until_ms is not None and since_ms > until_ms:
        raise UsageError("since timestamp must not be after until timestamp")

    since_val = since_ms or 0
    until_val = until_ms if until_ms is not None else 9_223_372_036_854_775_807
    return cached_records(
        cache,
        resolved.manifest_id,
        {
            "since_ms": since_val,
            "until_ms": until_val,
            "limit": limit,
            "offset": offset,
            "envelope": envelope,
        },
    )


# MCP record requests expose these independent selection options.
def read_records(
    cache: HealthCache, config: HealthConfig, manifest_id: str, selection: RecordSelection
) -> dict[str, object]:
    since, until = selection["since"], selection["until"]
    limit, offset = selection["limit"], selection["offset"]
    field, fields = selection["field"], selection["fields"]
    with cache.publication_lock():
        types = catalog_types(cache.load(), manifest_id, resolve=True)
        selected, resolved = _approved_record_fields(cache, config, types, field, fields)
        records = select_data(
            cache,
            config,
            manifest_id,
            {
                "since": since,
                "until": until,
                "limit": limit,
                "offset": offset,
                "envelope": False,
            },
        )
        is_hrv = len(types) == 1 and types[0].manifest_id == "com.samsung.health.hrv"
        clean_records = (
            [
                project_numeric_fields(record, selected, manifest_id=cast("str", resolved))
                for record in records
            ]
            if selected is not None
            else redact_raw_records(records, hrv=is_hrv)
        )
        return {
            "manifest_id": manifest_id,
            "count": len(clean_records),
            "offset": offset,
            "limit": limit,
            "next_offset": offset + len(clean_records) if len(clean_records) == limit else None,
            "records": clean_records,
        }


def _check_field_policies(
    cache: HealthCache, schemas: Registry, resolved: str, selected: list[str]
) -> None:
    policies = {item: field_selection_policy(resolved, item, schemas) for item in selected}
    if "invalid" in policies.values():
        raise UsageError("field selection is not approved for this manifest and field")
    observed = cache.numeric_fields(
        resolved, [item for item, policy in policies.items() if policy == "observed"]
    )
    if any(policy == "observed" and item not in observed for item, policy in policies.items()):
        raise UsageError("field selection is not approved for this manifest and field")


def _approved_record_fields(
    cache: HealthCache,
    config: HealthConfig,
    types: list[ManifestInfo],
    field: str | None,
    fields: list[str] | None,
) -> tuple[list[str] | None, str | None]:
    if field is not None and fields is not None:
        raise UsageError("choose field or fields, not both")
    selected = [field] if field is not None else fields
    resolved = None
    if selected is not None:
        _validate_fields(selected)
        schemas, _ = load_registry(config.cache_path)
        if len(types) != 1:
            raise UsageError("field selection is not approved for this manifest and field")
        resolved = types[0].manifest_id
        _check_field_policies(cache, schemas, resolved, selected)
    return selected, resolved

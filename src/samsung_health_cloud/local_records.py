from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .cache import HealthCache
from .exceptions import UsageError
from .metric_definitions import field_selection_policy, load_registry
from .record_output import project_numeric_fields, redact_raw_records

if TYPE_CHECKING:
    from .client import SamsungHealthLocalClient


def cached_records(
    cache: HealthCache,
    manifest_id: str,
    *,
    since_ms: int,
    until_ms: int,
    limit: int,
    offset: int,
    envelope: bool,
) -> list[dict]:
    reader = cache.envelopes if envelope else cache.records
    return reader(manifest_id, since_ms=since_ms, until_ms=until_ms, limit=limit, offset=offset)


def read_records(
    client,
    manifest_id: str,
    *,
    since: str | None,
    until: str | None,
    limit: int,
    offset: int,
    field: str | None,
    fields: list[str] | None,
) -> dict[str, Any]:
    with client.cache.publication_lock():
        types = client.types(manifest_id)
        selected, resolved = _approved_record_fields(client, types, field, fields)
        records = client.read_data(
            manifest_id=manifest_id,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            envelope=False,
        )
        is_hrv = len(types) == 1 and types[0]["manifest_id"] == "com.samsung.health.hrv"
        clean_records = (
            [project_numeric_fields(record, selected, manifest_id=resolved) for record in records]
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


def _approved_record_fields(
    client: SamsungHealthLocalClient,
    types: list[dict[str, Any]],
    field: str | None,
    fields: list[str] | None,
) -> tuple[list[str] | None, str | None]:
    if field is not None and fields is not None:
        raise UsageError("choose field or fields, not both")
    selected = [field] if field is not None else fields
    resolved = None
    if selected is not None:
        if (
            not isinstance(selected, list)
            or not 1 <= len(selected) <= 50
            or any(not isinstance(item, str) for item in selected)
            or len(set(selected)) != len(selected)
        ):
            raise UsageError("fields must contain 1 to 50 distinct field names")
        schemas, _ = load_registry(client.config.cache_path)
        if len(types) != 1:
            raise UsageError("field selection is not approved for this manifest and field")
        resolved = types[0]["manifest_id"]
        policies = {item: field_selection_policy(resolved, item, schemas) for item in selected}
        if "invalid" in policies.values():
            raise UsageError("field selection is not approved for this manifest and field")
        observed = client.cache.numeric_fields(
            resolved, [item for item, policy in policies.items() if policy == "observed"]
        )
        if any(policy == "observed" and item not in observed for item, policy in policies.items()):
            raise UsageError("field selection is not approved for this manifest and field")
    return selected, resolved

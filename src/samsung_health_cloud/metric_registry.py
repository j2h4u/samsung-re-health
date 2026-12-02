"""Refresh a metadata-only registry of Samsung manifest descriptions."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

import httpx
from defusedxml import ElementTree as SafeElementTree

from . import catalog_observer, ops_journal
from .catalog_credentials import read_manifest_authorization
from .exceptions import SamsungHealthCloudError
from .manifest_resolver import (
    DEFAULT_DEVICE_HEADERS,
    MAX_MANIFEST_NAMES,
    Manifest,
    ManifestResolver,
    Resolution,
    valid_manifest_name,
)

if TYPE_CHECKING:
    from .metric_definitions import Registry, RegistryDocumentation, RegistryField, RegistrySchema

_BATCH = 10
_MAX_XML = 512 * 1024
_MAX_ELEMENTS = 10000
_MAX_DEPTH = 64
_NAMESPACE = "http://schemas.samsung.com/2014/10/iot"


class _RegistrySummary(TypedDict):
    updated: int
    unchanged: int
    missing: int
    conflicting: int
    schemas: dict[str, dict[str, int]]


class _RegistryResult(TypedDict):
    version: int
    names: list[str]
    schemas: Registry
    statuses: dict[str, str]
    summary: _RegistrySummary


class _PublishedField(TypedDict):
    descriptions: list[RegistryDocumentation]


class _PublishedSchema(TypedDict):
    fields: list[_PublishedField]


def _names(value: object) -> set[str]:
    if not isinstance(value, list):
        raise ValueError("invalid names")
    values = cast("list[object]", value)
    if not values or len(values) > MAX_MANIFEST_NAMES:
        raise ValueError("invalid names")
    if any(not valid_manifest_name(n) for n in values):
        raise ValueError("invalid names")
    return set(cast("list[str]", values))


def _documentation(element: ET.Element, tag: str) -> list[RegistryDocumentation]:
    result: list[RegistryDocumentation] = []
    for child in element:
        local = child.tag.rsplit("}", 1)[-1]
        if local == tag:
            text = "".join(child.itertext()).strip()
            if text:
                result.append({"text": text, "attributes": dict(child.attrib)})
        elif local != "property":
            result.extend(_documentation(child, tag))
    return result


def _property(element: ET.Element, path: list[str]) -> RegistryField:
    attributes = {
        key: value for key, value in element.attrib.items() if key not in ("name", "type")
    }
    return {
        "path": path,
        "type": element.get("type"),
        "attributes": attributes,
        "constraints": [
            dict(item.attrib) for item in element if item.tag.rsplit("}", 1)[-1] == "validation"
        ],
        "descriptions": _documentation(element, "description"),
        "titles": _documentation(element, "title"),
        "formula": None,
    }


def _walk(element: ET.Element, path: list[str], depth: int) -> list[RegistryField]:
    if depth > _MAX_DEPTH:
        raise ValueError("manifest too deep")
    fields: list[RegistryField] = []
    for child in element:
        local = child.tag.rsplit("}", 1)[-1]
        child_name = child.get("name")
        child_path = path + ([child_name] if local == "property" and child_name else [])
        if local == "property":
            if not child_name:
                raise ValueError("property has no name")
            fields.append(_property(child, child_path))
        fields.extend(_walk(child, child_path, depth + 1))
    return fields


def _parse(xml: object, name: str, version: int) -> RegistrySchema:
    if (
        not isinstance(xml, str)
        or len(xml.encode("utf-8")) > _MAX_XML
        or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.IGNORECASE)
    ):
        raise ValueError("invalid XML")
    root = SafeElementTree.fromstring(
        xml, forbid_dtd=True, forbid_entities=True, forbid_external=True
    )
    if (
        root.tag != f"{{{_NAMESPACE}}}manifest"
        or root.get("id") != name
        or root.get("version") != str(version)
    ):
        raise ValueError("invalid manifest identity")
    elements = list(root.iter())
    if len(elements) > _MAX_ELEMENTS:
        raise ValueError("manifest too large")

    return {
        "fields": _walk(root, [], 0),
        "descriptions": _documentation(root, "description"),
        "titles": _documentation(root, "title"),
        "imports": [dict(item.attrib) for item in root if item.tag.rsplit("}", 1)[-1] == "import"],
        "provenance": "samsung_manifest_xml",
    }


def _resolve_parents(
    resolver: ManifestResolver, resolution: Resolution
) -> tuple[set[str], dict[str, str], dict[str, Manifest]]:
    names = {entry.name for entry in resolution.entries}
    statuses: dict[str, str] = {}
    resolved: dict[str, Manifest] = {}
    while True:
        pending: set[str] = set()
        for entry in resolution.entries:
            statuses[entry.name] = entry.status
            if entry.manifest:
                resolved[entry.name] = entry.manifest
                parent = entry.manifest.parent
                if parent and parent not in names:
                    names.add(parent)
                    pending.add(parent)
        if len(names) > MAX_MANIFEST_NAMES:
            raise ValueError("too many names")
        if not pending:
            break
        resolution = resolver.resolve(sorted(pending))
    return names, statuses, resolved


def _changed_names(
    schemas: Registry, statuses: dict[str, str], resolved: dict[str, Manifest]
) -> list[str]:
    changed: list[str] = []
    for name, manifest in resolved.items():
        old = schemas.get(name)
        if (
            isinstance(old, dict)
            and old.get("schema_revision") == manifest.schema_revision
            and old.get("manifest_version") == manifest.manifest_version
        ):
            statuses[name] = "unchanged"
        else:
            changed.append(name)
    return changed


def _parsed_row(
    row: object, batch: list[str], found: set[str], resolved: dict[str, Manifest]
) -> tuple[str, RegistrySchema]:
    if not isinstance(row, dict):
        raise ValueError("invalid manifest batch")
    fields = cast("dict[str, object]", row)
    name = fields.get("manifest_id")
    if not isinstance(name, str) or name not in batch or name in found:
        raise ValueError("invalid manifest batch")
    manifest = resolved[name]
    if (
        type(fields.get("manifest_cn")) is not int
        or fields["manifest_cn"] != manifest.schema_revision
        or type(fields.get("manifest_ver")) is not int
        or fields["manifest_ver"] != manifest.manifest_version
    ):
        raise ValueError("manifest revision changed")
    parsed = _parse(fields.get("data"), name, manifest.manifest_version)
    return name, {
        "schema_revision": manifest.schema_revision,
        "manifest_version": manifest.manifest_version,
        "parent": manifest.parent,
        **parsed,
    }


def _update_schemas(
    resolver: ManifestResolver,
    changed: list[str],
    schemas: Registry,
    statuses: dict[str, str],
    resolved: dict[str, Manifest],
) -> None:
    for offset in range(0, len(changed), _BATCH):
        batch = changed[offset : offset + _BATCH]
        rows = resolver.full_manifests(batch)
        if not isinstance(rows, list):
            raise ValueError("incomplete manifest batch")
        rows = cast("list[object]", rows)
        if len(rows) != len(batch):
            raise ValueError("incomplete manifest batch")
        found: set[str] = set()
        for row in rows:
            name, schemas[name] = _parsed_row(row, batch, found, resolved)
            statuses[name] = "updated"
            found.add(name)


def refresh(
    resolver: ManifestResolver, resolution: Resolution, previous: dict[str, object]
) -> _RegistryResult:
    schemas = dict(cast("Registry", previous.get("schemas", {})))
    names, statuses, resolved = _resolve_parents(resolver, resolution)
    changed = _changed_names(schemas, statuses, resolved)
    _update_schemas(resolver, changed, schemas, statuses, resolved)
    schema_counts = {}
    for name in sorted(resolved):
        if name in schemas:
            fields = cast("_PublishedSchema", schemas[name])["fields"]
            schema_counts[name] = {
                "fields": len(fields),
                "described_fields": sum(bool(field["descriptions"]) for field in fields),
            }
    counts: _RegistrySummary = {
        "updated": list(statuses.values()).count("updated"),
        "unchanged": list(statuses.values()).count("unchanged"),
        "missing": list(statuses.values()).count("missing"),
        "conflicting": list(statuses.values()).count("conflicting"),
        "schemas": schema_counts,
    }
    return {
        "version": 1,
        "names": sorted(names),
        "schemas": schemas,
        "statuses": statuses,
        "summary": counts,
    }


def _previous_registry(output_path: Path, names: set[str]) -> dict[str, object]:
    previous = cast(
        "dict[str, object]", json.loads(output_path.read_text()) if output_path.exists() else {}
    )
    if previous and (
        not isinstance(previous, dict)
        or previous.get("version") != 1
        or not isinstance(previous.get("schemas"), dict)
    ):
        raise ValueError("invalid registry")
    if previous.get("names"):
        names.update(_names(previous["names"]))
    return previous


def update(
    data: str, authorization_file: Path, output_path: Path, *, catalog_data: str | None = None
) -> int:
    run_id = ops_journal.new_run_id()
    started = time.monotonic()
    ops_journal.emit("registry", "started", run_id=run_id)
    outcome = "error"
    fields: dict[str, int] = {}
    tmp = None
    try:
        if len(data) > 1024 * 1024:
            raise ValueError("input too large")
        names = _names(cast("object", json.loads(data)))
        previous = _previous_registry(output_path, names)
        catalog = None if catalog_data is None else catalog_observer.parse_catalog(catalog_data)
        if catalog is not None:
            names.update(catalog)
        authorization = read_manifest_authorization(authorization_file)
        with httpx.Client(trust_env=False) as client:
            resolver = ManifestResolver(
                client, authorization=authorization, device_headers=DEFAULT_DEVICE_HEADERS
            )
            resolution = resolver.resolve(names)
            if catalog is not None:
                catalog_observer.record_observation(catalog, resolution, run_id)
            result = refresh(resolver, resolution, previous)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output_path.parent, delete=False
        ) as output:
            tmp = output.name
            json.dump(result, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        Path(tmp).replace(output_path)
        tmp = None
        summary = result["summary"]
        totals = {key: summary[key] for key in ("updated", "unchanged", "missing", "conflicting")}
        totals["schemas"] = len(summary["schemas"])
        fields = {
            "schemas_checked": sum(
                summary[key] for key in ("updated", "unchanged", "missing", "conflicting")
            ),
            "schemas_updated": summary["updated"],
        }
        outcome = "ok"
        sys.stdout.write(json.dumps(totals, sort_keys=True) + "\n")
        return 0
    except (OSError, ValueError, TypeError, RecursionError, ET.ParseError, SamsungHealthCloudError):
        sys.stdout.write(json.dumps({"error": "registry refresh failed"}) + "\n")
        return 1
    except KeyboardInterrupt:
        outcome = "cancelled"
        raise
    finally:
        if tmp:
            Path(tmp).unlink()
        ops_journal.emit(
            "registry",
            "finished",
            run_id=run_id,
            outcome=outcome,
            duration_ms=int((time.monotonic() - started) * 1000),
            **fields,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorization-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    return update(
        sys.stdin.read(1024 * 1024 + 1),
        cast("Path", args.authorization_file),
        cast("Path", args.output),
    )


if __name__ == "__main__":
    sys.exit(main())

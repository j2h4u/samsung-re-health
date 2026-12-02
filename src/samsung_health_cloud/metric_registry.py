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

import httpx

from . import catalog_observer, ops_journal
from .catalog_credentials import read_manifest_authorization
from .exceptions import SamsungHealthCloudError
from .manifest_resolver import (
    DEFAULT_DEVICE_HEADERS,
    MAX_MANIFEST_NAMES,
    ManifestResolver,
    Resolution,
    valid_manifest_name,
)

_BATCH = 10
_MAX_XML = 512 * 1024
_NAMESPACE = "http://schemas.samsung.com/2014/10/iot"


def _names(value: object) -> set[str]:
    if not isinstance(value, list) or not value or len(value) > MAX_MANIFEST_NAMES:
        raise ValueError("invalid names")
    if any(not valid_manifest_name(n) for n in value):
        raise ValueError("invalid names")
    return set(value)


def _parse(xml: object, name: str, version: int) -> dict:
    if (
        not isinstance(xml, str)
        or len(xml.encode("utf-8")) > _MAX_XML
        or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.IGNORECASE)
    ):
        raise ValueError("invalid XML")
    root = ET.fromstring(xml)
    if (
        root.tag != f"{{{_NAMESPACE}}}manifest"
        or root.get("id") != name
        or root.get("version") != str(version)
    ):
        raise ValueError("invalid manifest identity")
    elements = list(root.iter())
    if len(elements) > 10000:
        raise ValueError("manifest too large")

    def documentation(element: ET.Element, tag: str) -> list[dict]:
        result = []
        for child in element:
            local = child.tag.rsplit("}", 1)[-1]
            if local == tag:
                text = "".join(child.itertext()).strip()
                if text:
                    result.append({"text": text, "attributes": dict(child.attrib)})
            elif local != "property":
                result.extend(documentation(child, tag))
        return result

    def walk(element: ET.Element, path: list[str], depth: int) -> list[dict]:
        if depth > 64:
            raise ValueError("manifest too deep")
        fields = []
        for child in element:
            local = child.tag.rsplit("}", 1)[-1]
            child_path = path + (
                [child.get("name")] if local == "property" and child.get("name") else []
            )
            if local == "property":
                if not child.get("name"):
                    raise ValueError("property has no name")
                attributes = {
                    key: value for key, value in child.attrib.items() if key not in ("name", "type")
                }
                constraints = [
                    dict(item.attrib)
                    for item in child
                    if item.tag.rsplit("}", 1)[-1] == "validation"
                ]
                fields.append(
                    {
                        "path": child_path,
                        "type": child.get("type"),
                        "attributes": attributes,
                        "constraints": constraints,
                        "descriptions": documentation(child, "description"),
                        "titles": documentation(child, "title"),
                        "formula": None,
                    }
                )
            fields.extend(walk(child, child_path, depth + 1))
        return fields

    return {
        "fields": walk(root, [], 0),
        "descriptions": documentation(root, "description"),
        "titles": documentation(root, "title"),
        "imports": [dict(item.attrib) for item in root if item.tag.rsplit("}", 1)[-1] == "import"],
        "provenance": "samsung_manifest_xml",
    }


def refresh(resolver: ManifestResolver, resolution: Resolution, previous: dict) -> dict:
    schemas = dict(previous.get("schemas", {}))
    names = {entry.name for entry in resolution.entries}
    statuses = {}
    resolved = {}
    while True:
        pending = set()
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
    changed = []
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
    for offset in range(0, len(changed), _BATCH):
        batch = changed[offset : offset + _BATCH]
        rows = resolver.full_manifests(batch)
        if not isinstance(rows, list) or len(rows) != len(batch):
            raise ValueError("incomplete manifest batch")
        found = set()
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("manifest_id") not in batch
                or row["manifest_id"] in found
            ):
                raise ValueError("invalid manifest batch")
            name = row["manifest_id"]
            manifest = resolved[name]
            if (
                type(row.get("manifest_cn")) is not int
                or row["manifest_cn"] != manifest.schema_revision
                or type(row.get("manifest_ver")) is not int
                or row["manifest_ver"] != manifest.manifest_version
            ):
                raise ValueError("manifest revision changed")
            parsed = _parse(row.get("data"), name, manifest.manifest_version)
            schemas[name] = {
                "schema_revision": manifest.schema_revision,
                "manifest_version": manifest.manifest_version,
                "parent": manifest.parent,
                **parsed,
            }
            statuses[name] = "updated"
            found.add(name)
    counts = {
        status: list(statuses.values()).count(status)
        for status in ("updated", "unchanged", "missing", "conflicting")
    }
    counts["schemas"] = {
        name: {
            "fields": len(schemas[name]["fields"]),
            "described_fields": sum(
                bool(field["descriptions"]) for field in schemas[name]["fields"]
            ),
        }
        for name in sorted(resolved)
        if name in schemas
    }
    return {
        "version": 1,
        "names": sorted(names),
        "schemas": schemas,
        "statuses": statuses,
        "summary": counts,
    }


def update(
    data: str, authorization_file: Path, output_path: Path, *, catalog_data: str | None = None
) -> int:
    run_id = ops_journal.new_run_id()
    started = time.monotonic()
    ops_journal.emit("registry", "started", run_id=run_id)
    outcome = "error"
    fields = {}
    tmp = None
    try:
        if len(data) > 1024 * 1024:
            raise ValueError("input too large")
        names = _names(json.loads(data))
        previous = json.loads(output_path.read_text()) if output_path.exists() else {}
        if previous and (
            not isinstance(previous, dict)
            or previous.get("version") != 1
            or not isinstance(previous.get("schemas"), dict)
        ):
            raise ValueError("invalid registry")
        if previous.get("names"):
            names.update(_names(previous["names"]))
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
        totals = {key: count for key, count in summary.items() if key != "schemas"}
        totals["schemas"] = len(summary["schemas"])
        fields = {
            "schemas_checked": sum(
                summary[key] for key in ("updated", "unchanged", "missing", "conflicting")
            ),
            "schemas_updated": summary["updated"],
        }
        outcome = "ok"
        print(json.dumps(totals, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, RecursionError, ET.ParseError, SamsungHealthCloudError):
        print(json.dumps({"error": "registry refresh failed"}))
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
    return update(sys.stdin.read(1024 * 1024 + 1), args.authorization_file, args.output)


if __name__ == "__main__":
    sys.exit(main())

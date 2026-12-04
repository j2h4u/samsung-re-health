"""Observe metadata for the active catalogue supplied on standard input."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx

from . import ops_journal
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

_STATUSES = (
    "unchanged",
    "higher",
    "lower",
    "same_revision_version_changed",
    "missing",
    "conflicting",
)
Catalog = dict[str, tuple[int, int]]


def _catalog_row(row: object) -> tuple[str, int, int]:
    if not isinstance(row, dict):
        raise ValueError
    fields = cast("dict[object, object]", row)
    if set(fields) != {"manifest_id", "schema_revision", "manifest_version"}:
        raise ValueError
    name = fields["manifest_id"]
    revision, version = fields["schema_revision"], fields["manifest_version"]
    if not isinstance(name, str) or not valid_manifest_name(name):
        raise ValueError
    if type(revision) is not int or revision < 0:
        raise ValueError
    if type(version) is not int or version < 0:
        raise ValueError
    return name, revision, version


def parse_catalog(data: str) -> Catalog:
    try:
        if len(data) > 1024 * 1024:
            raise ValueError
        rows = cast("object", json.loads(data))
        if not isinstance(rows, list):
            raise ValueError
        rows = cast("list[object]", rows)
        if len(rows) > MAX_MANIFEST_NAMES:
            raise ValueError
        catalog: Catalog = {}
        for row in cast("list[object]", rows):
            name, revision, version = _catalog_row(row)
            if name in catalog:
                raise ValueError
            catalog[name] = (revision, version)
        return catalog
    except (ValueError, UnicodeError):
        raise SamsungHealthCloudError("invalid active catalogue input") from None


def _manifest_status(manifest: Manifest, revision: int, version: int) -> str:
    if manifest.schema_revision > revision:
        return "higher"
    if manifest.schema_revision < revision:
        return "lower"
    if manifest.manifest_version != version:
        return "same_revision_version_changed"
    return "unchanged"


def _classify(
    catalog: Catalog, resolution: Resolution
) -> tuple[dict[str, int], dict[str, list[dict[str, str | int | None]]]]:
    counts: dict[str, int] = dict.fromkeys(_STATUSES, 0)
    actionable: dict[str, list[dict[str, str | int | None]]] = {
        status: [] for status in _STATUSES if status != "unchanged"
    }
    for entry in resolution.entries:
        if entry.name not in catalog:
            continue
        status: str = entry.status
        if entry.manifest is not None:
            old_revision, old_version = catalog[entry.name]
            status = _manifest_status(entry.manifest, old_revision, old_version)
        counts[status] += 1
        if status != "unchanged":
            old_revision, old_version = catalog[entry.name]
            actionable[status].append(
                {
                    "name": entry.name,
                    "published_revision": old_revision,
                    "published_version": old_version,
                    "observed_revision": entry.manifest.schema_revision if entry.manifest else None,
                    "observed_version": entry.manifest.manifest_version if entry.manifest else None,
                }
            )
    return counts, actionable


def _write_report(catalog: Catalog, resolution: Resolution) -> dict[str, int | bool]:
    counts, actionable = _classify(catalog, resolution)
    report: dict[str, object] = {
        "checked_at": datetime.now(UTC).isoformat(),
        "counts": counts,
        "actionable": actionable,
    }
    sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
    sys.stdout.flush()
    return {
        "schemas_checked": sum(counts.values()),
        "changed": any(count for status, count in counts.items() if status != "unchanged"),
    }


def record_observation(catalog: Catalog, resolution: Resolution, run_id: str) -> None:
    started = time.monotonic()
    ops_journal.emit("catalog", "started", run_id=run_id)
    fields = _write_report(catalog, resolution)
    ops_journal.emit(
        "catalog",
        "finished",
        run_id=run_id,
        outcome="ok",
        duration_ms=int((time.monotonic() - started) * 1000),
        **fields,
    )


def observe(data: str, authorization_file: Path) -> int:
    run_id = ops_journal.new_run_id()
    started = time.monotonic()
    ops_journal.emit("catalog", "started", run_id=run_id)
    phase = "input"
    outcome = "error"
    fields: dict[str, int | bool] = {}
    try:
        catalog = parse_catalog(data)
        if not catalog:
            raise SamsungHealthCloudError("empty active catalogue input")
        phase = "authorization"
        authorization = read_manifest_authorization(authorization_file)
        phase = "resolver"
        with httpx.Client(trust_env=False) as client:
            resolution = ManifestResolver(
                client, authorization=authorization, device_headers=DEFAULT_DEVICE_HEADERS
            ).resolve(list(catalog))
        fields = _write_report(catalog, resolution)
        outcome = "ok"
    except (SamsungHealthCloudError, ValueError):
        report = {"checked_at": datetime.now(UTC).isoformat(), "error": phase}
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        return 1
    except KeyboardInterrupt:
        outcome = "cancelled"
        raise
    finally:
        ops_journal.emit(
            "catalog",
            "finished",
            run_id=run_id,
            outcome=outcome,
            duration_ms=int((time.monotonic() - started) * 1000),
            **fields,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorization-file", type=Path, required=True)
    args = parser.parse_args(argv)
    return observe(sys.stdin.read(1024 * 1024 + 1), cast("Path", args.authorization_file))


if __name__ == "__main__":
    sys.exit(main())

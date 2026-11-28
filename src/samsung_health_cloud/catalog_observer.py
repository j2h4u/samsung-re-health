"""Observe metadata for the active catalogue supplied on standard input."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import ops_journal
from .catalog_refresh import _DEVICE_HEADERS
from .exceptions import SamsungHealthCloudError
from .manifest_resolver import _NAME, ManifestResolver, Resolution

_STATUSES = ("unchanged", "higher", "lower", "same_revision_version_changed", "missing", "conflicting")


def _authorization(path: Path) -> str:
    try:
        with path.open(encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError
            text = source.read(65537)
        prefix = "SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION="
        if len(text) > 65536 or not text.startswith(prefix):
            raise ValueError
        value = json.loads(text[len(prefix):])
        if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
            raise ValueError
        return value
    except (OSError, ValueError, UnicodeError):
        raise SamsungHealthCloudError("cannot read private manifest authorization file") from None


def _catalog() -> dict[str, tuple[int, int]]:
    try:
        data = sys.stdin.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError
        rows = json.loads(data)
        if not isinstance(rows, list) or not 0 < len(rows) <= 1000:
            raise ValueError
        catalog = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"manifest_id", "schema_revision", "manifest_version"}:
                raise ValueError
            name, revision, version = row["manifest_id"], row["schema_revision"], row["manifest_version"]
            if (not isinstance(name, str) or len(name) > 255 or not _NAME.fullmatch(name)
                    or name in catalog or type(revision) is not int or revision < 0
                    or type(version) is not int or version < 0):
                raise ValueError
            catalog[name] = (revision, version)
        return catalog
    except (ValueError, UnicodeError):
        raise SamsungHealthCloudError("invalid or empty active catalogue input") from None


def _classify(catalog: dict[str, tuple[int, int]], resolution: Resolution) -> tuple[dict, dict]:
    counts = dict.fromkeys(_STATUSES, 0)
    actionable = {status: [] for status in _STATUSES if status != "unchanged"}
    for entry in resolution.entries:
        status = entry.status
        if entry.manifest is not None:
            old_revision, old_version = catalog[entry.name]
            manifest = entry.manifest
            if manifest.schema_revision > old_revision:
                status = "higher"
            elif manifest.schema_revision < old_revision:
                status = "lower"
            elif manifest.manifest_version != old_version:
                status = "same_revision_version_changed"
            else:
                status = "unchanged"
        counts[status] += 1
        if status != "unchanged":
            old_revision, old_version = catalog[entry.name]
            actionable[status].append({
                "name": entry.name,
                "published_revision": old_revision,
                "published_version": old_version,
                "observed_revision": entry.manifest.schema_revision if entry.manifest else None,
                "observed_version": entry.manifest.manifest_version if entry.manifest else None,
            })
    return counts, actionable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorization-file", type=Path, required=True)
    args = parser.parse_args(argv)
    run_id = ops_journal.new_run_id()
    started = time.monotonic()
    ops_journal.emit("catalog", "started", run_id=run_id)
    report = {"checked_at": datetime.now(UTC).isoformat()}
    phase = "input"
    outcome = "error"
    fields = {}
    try:
        catalog = _catalog()
        phase = "authorization"
        authorization = _authorization(args.authorization_file)
        phase = "resolver"
        with httpx.Client(trust_env=False) as client:
            resolution = ManifestResolver(client, authorization=authorization, device_headers=_DEVICE_HEADERS).resolve(list(catalog))
        report["counts"], report["actionable"] = _classify(catalog, resolution)
        fields = {"schemas_checked": sum(report["counts"].values()),
                  "changed": any(count for status, count in report["counts"].items() if status != "unchanged")}
        outcome = "ok"
    except (SamsungHealthCloudError, ValueError):
        report["error"] = phase
        print(json.dumps(report, sort_keys=True))
        return 1
    except KeyboardInterrupt:
        outcome = "cancelled"
        raise
    finally:
        ops_journal.emit("catalog", "finished", run_id=run_id, outcome=outcome,
                         duration_ms=int((time.monotonic() - started) * 1000), **fields)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

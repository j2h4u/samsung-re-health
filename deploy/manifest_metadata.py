#!/usr/bin/env python3
"""Read the manifest metadata needed by host-side discovery jobs."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def _read(path: Path, *, metadata: bool = False) -> list[tuple]:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if metadata:
            return db.execute(
                "SELECT manifest_id, schema_revision, manifest_version FROM manifests ORDER BY manifest_id"
            ).fetchall()
        return db.execute("SELECT manifest_id FROM manifests ORDER BY manifest_id").fetchall()


def read_manifest_names(path: Path) -> list[str]:
    return [row[0] for row in _read(path)]


def read_manifest_metadata(path: Path) -> list[dict]:
    fields = ("manifest_id", "schema_revision", "manifest_version")
    return [dict(zip(fields, row, strict=True)) for row in _read(path, metadata=True)]


class _Arguments(argparse.Namespace):
    cache: Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("cache", type=Path)
    args = parser.parse_args(namespace=_Arguments())
    try:
        print(json.dumps(read_manifest_metadata(args.cache)))
    except (OSError, sqlite3.Error, ValueError):
        print("invalid cache source", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

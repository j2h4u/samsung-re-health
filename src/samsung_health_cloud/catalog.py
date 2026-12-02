from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import cast

from .exceptions import SamsungHealthCloudError
from .file_lock import atomic_binary_writer
from .models import ManifestInfo

__all__ = ["CatalogStore", "ManifestInfo"]


def _manifest_from_json(value: object) -> ManifestInfo:
    if not isinstance(value, dict):
        raise ValueError("invalid catalog entry")
    fields = cast("dict[object, object]", value)
    if set(fields) - {"manifest_id", "schema_revision", "manifest_version", "push_id"}:
        raise ValueError("invalid catalog entry")
    name, revision, version = (
        fields["manifest_id"],
        fields["schema_revision"],
        fields["manifest_version"],
    )
    push_id = fields.get("push_id", "")
    if not isinstance(name, str) or not isinstance(push_id, str):
        raise ValueError("invalid catalog entry")
    if not isinstance(revision, int) or not isinstance(version, int):
        raise ValueError("invalid catalog entry")
    return ManifestInfo(name, revision, version, push_id)


def parse_catalog(data: str | bytes) -> list[ManifestInfo]:
    payload = cast("object", json.loads(data))
    if not isinstance(payload, dict):
        raise ValueError("invalid catalog")
    rows = cast("dict[object, object]", payload)["manifests"]
    if not isinstance(rows, list):
        raise ValueError("invalid catalog")
    manifests = [_manifest_from_json(entry) for entry in cast("list[object]", rows)]
    if not manifests or len({item.manifest_id for item in manifests}) != len(manifests):
        raise ValueError("catalog must be nonempty and have unique manifest IDs")
    return manifests


class CatalogStore:
    """Private published catalog used by the runtime client."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[ManifestInfo]:
        try:
            return parse_catalog(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SamsungHealthCloudError("unable to read Samsung Health manifest catalog") from exc

    def save(self, manifests: Iterable[ManifestInfo]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "manifests": [
                asdict(item) for item in sorted(manifests, key=lambda item: item.manifest_id)
            ]
        }
        with atomic_binary_writer(self.path) as stream:
            encoder = json.JSONEncoder(ensure_ascii=False, indent=2, sort_keys=True)
            for chunk in encoder.iterencode(payload):
                stream.write(chunk.replace("\n", os.linesep).encode("utf-8"))
            stream.write(os.linesep.encode("utf-8"))

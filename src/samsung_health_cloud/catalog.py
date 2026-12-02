from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path

from .exceptions import SamsungHealthCloudError
from .models import ManifestInfo

__all__ = ["CatalogStore", "ManifestInfo"]


class CatalogStore:
    """Private published catalog used by the runtime client."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[ManifestInfo]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            manifests = [ManifestInfo(**entry) for entry in payload["manifests"]]
            if not manifests or len({item.manifest_id for item in manifests}) != len(manifests):
                raise ValueError("catalog must be nonempty and have unique manifest IDs")
            return manifests
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SamsungHealthCloudError("unable to read Samsung Health manifest catalog") from exc

    def save(self, manifests: Iterable[ManifestInfo]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "manifests": [
                asdict(item) for item in sorted(manifests, key=lambda item: item.manifest_id)
            ]
        }
        fd, temporary_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        temporary = Path(temporary_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            Path(temporary).replace(self.path)
            Path(self.path).chmod(0o600)
        finally:
            temporary.unlink(missing_ok=True)

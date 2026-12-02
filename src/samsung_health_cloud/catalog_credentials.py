"""Read the private authorization used for manifest metadata requests."""

import json
import os
import stat
from pathlib import Path
from typing import cast

from .exceptions import SamsungHealthCloudError

_MAX_AUTHORIZATION_FILE = 65536


def read_manifest_authorization(path: Path) -> str:
    try:
        with path.open(encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError
            text = source.read(_MAX_AUTHORIZATION_FILE + 1)
        prefix = "SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION="
        if len(text) > _MAX_AUTHORIZATION_FILE or not text.startswith(prefix):
            raise ValueError
        value = cast("object", json.loads(text[len(prefix) :]))
        if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
            raise ValueError
        return value
    except (OSError, ValueError, UnicodeError):
        raise SamsungHealthCloudError("cannot read private manifest authorization file") from None

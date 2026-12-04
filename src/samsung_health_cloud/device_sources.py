"""Attribution from Samsung record metadata and known device profiles."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

DEVICE_PROFILE = "com.samsung.health.device_profile"
_DEVICE_ID = re.compile(r"[A-Za-z0-9_+/=-]{1,64}")
_APP_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()-]{0,47}")
_MAX_APP_LENGTH = 255


def _device_key(value: object) -> str | None:
    if not isinstance(value, str) or not _DEVICE_ID.fullmatch(value):
        return None
    return sha256(b"samsung-health-source-device\0" + value.encode()).hexdigest()


def _app_id(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= _MAX_APP_LENGTH and _APP_ID.fullmatch(value):
        return value
    return None


def _model(value: object) -> str | None:
    return value if isinstance(value, str) and _MODEL.fullmatch(value) else None


def source_columns(
    record: Mapping[str, object], models: Mapping[str, str]
) -> tuple[str | None, str | None, str | None, str | None]:
    key = _device_key(record.get("deviceuuid"))
    return (
        _app_id(record.get("pkg_name")),
        _app_id(record.get("source_pkg_name")),
        key,
        models.get(key) if key else None,
    )


def profile_models(profiles: Iterable[Mapping[str, object]]) -> dict[str, str]:
    models: dict[str, str] = {}
    for profile in profiles:
        model = _model(profile.get("model"))
        if not model:
            continue
        for name in ("deviceuuid", "legacy_deviceuuid"):
            if key := _device_key(profile.get(name)):
                models[key] = model
    return models

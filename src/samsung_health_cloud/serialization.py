from __future__ import annotations

import json
from typing import cast

__all__ = ["envelope", "error_envelope", "format_output", "redact_secrets"]

_SECRET_KEYS = {
    "token",
    "access_token",
    "refresh_token",
    "health_access_token",
    "health_refresh_token",
    "cloud_token",
    "userauth_token",
    "persistent_master_token",
    "authorization",
    "downloadurls",
    "download_urls",
}


def record_from_envelope(envelope_json: str, *, error: str) -> dict[str, object]:
    parsed = cast("object", json.loads(envelope_json))
    if not isinstance(parsed, dict):
        raise ValueError(error)
    record = cast("dict[str, object]", parsed).get("data")
    if not isinstance(record, dict):
        raise ValueError(error)
    return cast("dict[str, object]", record)


def _redact_field(key: str, value: object) -> object:
    low = key.lower()
    if low in _SECRET_KEYS:
        return "<redacted>"
    if any(
        part in low
        for part in ("token", "authorization", "secret", "password", "private_", "credential")
    ):
        return cast(
            "object",
            "<redacted>" if isinstance(value, (str, dict, list, tuple)) and value else value,
        )
    return redact_secrets(value)


def redact_secrets(data: object) -> object:
    if isinstance(data, dict):
        result: dict[str, object] = {}
        for key, value in cast("dict[object, object]", data).items():
            if not isinstance(key, str):
                key = json.dumps(key, ensure_ascii=False)
            result[key] = _redact_field(key, value)
        return result
    if isinstance(data, list):
        return [redact_secrets(item) for item in cast("list[object]", data)]
    if isinstance(data, tuple):
        return tuple(redact_secrets(item) for item in cast("tuple[object, ...]", data))
    return data


def envelope(
    data: object,
    *,
    schema_version: str = "1.0",
    meta: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "ok": True,
        "schema_version": schema_version,
        "data": redact_secrets(data),
        "meta": meta or {},
    }


def error_envelope(
    code: str,
    message: str,
    *,
    schema_version: str = "1.0",
    details: dict[str, object] | None = None,
) -> dict[str, object]:
    err_obj: dict[str, object] = {"code": code, "message": message}
    if details:
        err_obj["details"] = redact_secrets(details)
    return {
        "ok": False,
        "schema_version": schema_version,
        "error": err_obj,
    }


def format_output(payload: dict[str, object], output_format: str = "json") -> str:
    if output_format == "jsonl":
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

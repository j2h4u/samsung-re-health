from __future__ import annotations

import base64
import binascii
import gzip
import io
import json
import math
import zlib
from typing import Any

from .metric_forms import SCALAR_TIME_FIELDS
from .semantics import SCALAR_MISSING_VALUES

__all__ = ["envelope", "error_envelope", "format_output", "redact_raw_records", "redact_secrets"]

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

_SAFE_RECORD_KEYS = {
    # Timestamps
    "start_time",
    "end_time",
    "create_time",
    "update_time",
    "time_offset",
    "day_time",
    "sleep_date",
    "record_time",
    "timestamp",
    # Metrics
    "count",
    "step_count",
    "calorie",
    "distance",
    "speed",
    "duration",
    "mean_heart_rate",
    "min_heart_rate",
    "max_heart_rate",
    "heart_rate",
    "spo2",
    "oxygen_saturation",
    "weight",
    "height",
    "body_fat",
    "muscle_mass",
    "stage",
    "quality",
    "score",
    "exercise_type",
    "custom_type",
    "systolic",
    "diastolic",
    "pulse",
    "glucose",
    "temperature",
    "caffeine_amount",
    "water_amount",
    "stress_level",
    "source_type",
    # Flags
    "needToDecrypt",
}

_FORBIDDEN_RECORD_KEYS = {
    "datauuid",
    "binning_datauuid",
    "deviceuuid",
    "user_id",
    "cdid",
    "registration_id",
    "downloadurls",
    "download_urls",
    "url",
    "uri",
    "path",
    "file_path",
    "local_path",
    "latitude",
    "longitude",
    "altitude",
    "location",
    "gps",
    "device_id",
    "mac_address",
    "bssid",
    "ssid",
    "imei",
    "serial_number",
    "hardware",
    "comment",
    "note",
    "memo",
    "title",
    "description",
    "label",
    "text",
    "files",
    "source_pkg_name",
}


def redact_secrets(data: Any) -> Any:
    if isinstance(data, dict):
        result: dict[str, Any] = {}
        for key, value in data.items():
            if not isinstance(key, str):
                key = json.dumps(key, ensure_ascii=False)
            low = key.lower()
            if low in _SECRET_KEYS:
                result[key] = "<redacted>"
            elif any(
                s in low
                for s in (
                    "token",
                    "authorization",
                    "secret",
                    "password",
                    "private_",
                    "credential",
                )
            ):
                result[key] = (
                    "<redacted>" if isinstance(value, (str, dict, list, tuple)) and value else value
                )
            else:
                result[key] = redact_secrets(value)
        return result
    if isinstance(data, list):
        return [redact_secrets(item) for item in data]
    if isinstance(data, tuple):
        return tuple(redact_secrets(item) for item in data)
    return data


def _hrv_intervals(value: Any) -> list[dict[str, int | float]] | None:
    # Bound both input and inflated output before parsing untrusted cached data.
    max_size = 32 * 1024
    if not isinstance(value, str) or len(value) > 4 * ((max_size + 2) // 3):
        return None
    try:
        compressed = base64.b64decode(value, validate=True)
        if len(compressed) > max_size:
            return None
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            decoded = stream.read(max_size + 1)
        if len(decoded) > max_size:
            return None
        intervals = json.loads(decoded)
    except (ValueError, binascii.Error, OSError, EOFError, RecursionError, zlib.error):
        return None
    if not isinstance(intervals, list):
        return None
    result = []
    for interval in intervals:
        if not isinstance(interval, dict):
            return None
        start, end = interval.get("start_time"), interval.get("end_time")
        rmssd, sdnn = interval.get("rmssd"), interval.get("sdnn")
        if not (
            type(start) is int
            and type(end) is int
            and 0 <= start <= end < 2**63
            and all(
                type(v) in (int, float) and (type(v) is int or math.isfinite(v))
                for v in (rmssd, sdnn)
            )
        ):
            return None
        result.append({"start_time": start, "end_time": end, "rmssd": rmssd, "sdnn": sdnn})
    return result


def is_visible_record_field(field: str) -> bool:
    return field.lower() in _SAFE_RECORD_KEYS and field.lower() not in _FORBIDDEN_RECORD_KEYS


def project_numeric_fields(
    record: dict[str, Any], fields: list[str], *, manifest_id: str
) -> dict[str, Any]:
    """Project approved measurements and their timestamps."""
    clocks = ("start_time", "end_time", "day_time", "sleep_date", "record_time", "timestamp")
    if clock := SCALAR_TIME_FIELDS.get(manifest_id):
        clocks += (clock,)
    projected = {
        key: record[key]
        for key in clocks
        if key in record
        and (
            type(record[key]) is int or (type(record[key]) is float and math.isfinite(record[key]))
        )
    }
    for field in fields:
        value = record.get(field)
        if value == SCALAR_MISSING_VALUES.get((manifest_id, field)):
            value = None
        projected[field] = (
            value if type(value) is int or (type(value) is float and math.isfinite(value)) else None
        )
    return projected


def redact_raw_records(records: list[dict[str, Any]], *, hrv: bool = False) -> list[dict[str, Any]]:
    """Fail-closed raw record privacy redaction for MCP opt-in record tool."""
    redacted_list: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        cleaned: dict[str, Any] = {}
        for k, v in record.items():
            k_low = k.lower()
            if k_low in _FORBIDDEN_RECORD_KEYS:
                cleaned[k] = "[REDACTED]"
            elif is_visible_record_field(k):
                if isinstance(v, (int, float, bool)) or v is None:
                    cleaned[k] = v
                elif isinstance(v, str):
                    if any(ord(c) < 32 or ord(c) == 127 for c in v) or len(v) > 200:
                        cleaned[k] = "[REDACTED]"
                    else:
                        cleaned[k] = v
                elif isinstance(v, (dict, list)):
                    cleaned[k] = "[REDACTED]"
                else:
                    cleaned[k] = "[REDACTED]"
            else:
                # Unknown key -> fail closed
                cleaned[k] = "[REDACTED]"
        if hrv and "binning_data" in record:
            cleaned["hrv_intervals"] = _hrv_intervals(record["binning_data"])
        redacted_list.append(cleaned)
    return redacted_list


def envelope(
    data: Any,
    *,
    schema_version: str = "1.0",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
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
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    err_obj: dict[str, Any] = {"code": code, "message": message}
    if details:
        err_obj["details"] = redact_secrets(details)
    return {
        "ok": False,
        "schema_version": schema_version,
        "error": err_obj,
    }


def format_output(payload: dict[str, Any], output_format: str = "json") -> str:
    if output_format == "jsonl":
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

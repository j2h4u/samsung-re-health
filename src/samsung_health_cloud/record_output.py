from __future__ import annotations

import base64
import binascii
import gzip
import io
import json
import math
import re
import zlib
from typing import cast

from .metric_forms import SCALAR_TIME_FIELDS
from .semantics import SCALAR_MISSING_VALUES
from .serialization import redact_secrets
from .stored_payloads import MAX_DEPTH, MAX_INFLATED, decode_payload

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


def _valid_hrv_interval(start: object, end: object, rmssd: object, sdnn: object) -> bool:
    return (
        type(start) is int
        and type(end) is int
        and 0 <= start <= end < 2**63
        and all(_finite_number(v) for v in (rmssd, sdnn))
    )


def _decode_hrv_intervals(value: object) -> object:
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
        return cast(object, json.loads(decoded))
    except (ValueError, binascii.Error, OSError, EOFError, RecursionError, zlib.error):
        return None


def _hrv_intervals(value: object) -> list[dict[str, int | float]] | None:
    intervals = _decode_hrv_intervals(value)
    if not isinstance(intervals, list):
        return None
    result: list[dict[str, int | float]] = []
    for interval in cast(list[object], intervals):
        if not isinstance(interval, dict):
            return None
        interval = cast(dict[object, object], interval)
        start, end = interval.get("start_time"), interval.get("end_time")
        rmssd, sdnn = interval.get("rmssd"), interval.get("sdnn")
        if not _valid_hrv_interval(start, end, rmssd, sdnn):
            return None
        result.append(
            cast(
                dict[str, int | float],
                {"start_time": start, "end_time": end, "rmssd": rmssd, "sdnn": sdnn},
            )
        )
    return result


def is_visible_record_field(field: str) -> bool:
    return field.lower() in _SAFE_RECORD_KEYS and field.lower() not in _FORBIDDEN_RECORD_KEYS


def _finite_number(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def project_numeric_fields(
    record: dict[str, object], fields: list[str], *, manifest_id: str
) -> dict[str, object]:
    """Project approved measurements and their timestamps."""
    clocks = ("start_time", "end_time", "day_time", "sleep_date", "record_time", "timestamp")
    if clock := SCALAR_TIME_FIELDS.get(manifest_id):
        clocks += (clock,)
    projected = {
        key: record[key] for key in clocks if key in record and _finite_number(record[key])
    }
    for field in fields:
        value = record.get(field)
        if value == SCALAR_MISSING_VALUES.get((manifest_id, field)):
            value = None
        projected[field] = value if _finite_number(value) else None
    return projected


_MAX_VISIBLE_STRING = 200
_CONTROL_CHARACTER = 32
_DELETE_CHARACTER = 127


def _visible_value(value: object) -> object:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if (
        isinstance(value, str)
        and len(value) <= _MAX_VISIBLE_STRING
        and not any(ord(c) < _CONTROL_CHARACTER or ord(c) == _DELETE_CHARACTER for c in value)
    ):
        return value
    return "[REDACTED]"


def redact_raw_records(
    records: list[dict[str, object]], *, hrv: bool = False
) -> list[dict[str, object]]:
    """Fail-closed raw record privacy redaction for MCP opt-in record tool."""
    redacted_list: list[dict[str, object]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        cleaned: dict[str, object] = {}
        for k, v in record.items():
            k_low = k.lower()
            if k_low in _FORBIDDEN_RECORD_KEYS:
                cleaned[k] = "[REDACTED]"
            elif is_visible_record_field(k):
                cleaned[k] = _visible_value(v)
            else:
                # Unknown key -> fail closed
                cleaned[k] = "[REDACTED]"
        if hrv and "binning_data" in record:
            cleaned["hrv_intervals"] = _hrv_intervals(record["binning_data"])
        redacted_list.append(cleaned)
    return redacted_list


_KEY_SEPARATORS = re.compile(r"[^a-z0-9]")
_SQL_PRIVATE_KEYS = {_KEY_SEPARATORS.sub("", key) for key in _FORBIDDEN_RECORD_KEYS} | {
    "id",
    "datakey",
    "lat",
    "lon",
    "lng",
    "geo",
    "route",
    "routeid",
}
_SQL_PRIVATE_KEY_PARTS = (
    "uuid",
    "identifier",
    "latitude",
    "longitude",
    "altitude",
    "location",
    "coordinate",
    "geohash",
    "deviceid",
    "filepath",
)
_URL = re.compile(r"(?:https?://|ftp://|file://|www\.)", re.IGNORECASE)
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_BASE64_HEADER_LENGTH = 8
_ZLIB_HEADER_LENGTH = 2
_ZLIB_MAGIC = 0x78


class _SqlRecordCleaner:
    def __init__(self, binary_fields: frozenset[str]) -> None:
        self.binary_fields = binary_fields
        self.omit = object()
        self.remaining = MAX_INFLATED

    def clean_mapping(self, value: dict[object, object], depth: int) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            normalized = _KEY_SEPARATORS.sub("", key.lower())
            if (
                normalized in _SQL_PRIVATE_KEYS
                or key.startswith("_")
                or redact_secrets({key: "private"}) == {key: "<redacted>"}
                or any(part in normalized for part in _SQL_PRIVATE_KEY_PARTS)
            ):
                continue
            cleaned = self.clean(item, depth + 1, depth == 0 and key in self.binary_fields)
            if cleaned is not self.omit:
                result[key] = cleaned
        return result

    def clean_text(self, value: str, depth: int, binary: bool) -> object:
        if _URL.search(value) or _UUID.search(value):
            return self.omit
        stripped = value.strip()
        compressed = _compressed_text(stripped)
        if binary or compressed or stripped.startswith(("{", "[")):
            return self.decode_text(value, stripped, depth, binary or compressed)
        return value

    def decode_text(self, value: str, stripped: str, depth: int, binary: bool) -> object:
        if len(stripped) > self.remaining or self.remaining <= 0:
            return self.omit
        try:
            decoded = decode_payload(value, max_size=self.remaining)
        except ValueError:
            return self.omit
        if not isinstance(decoded, str):
            self.remaining -= len(json.dumps(decoded, ensure_ascii=False).encode("utf-8"))
            return self.clean(decoded, depth + 1)
        return self.omit if binary else value

    def clean(self, value: object, depth: int = 0, binary: bool = False) -> object:
        if depth > MAX_DEPTH:
            return self.omit
        if isinstance(value, dict):
            return self.clean_mapping(cast(dict[object, object], value), depth)
        if isinstance(value, list):
            return [
                None if (cleaned := self.clean(item, depth + 1)) is self.omit else cleaned
                for item in cast(list[object], value)
            ]
        if isinstance(value, str):
            return self.clean_text(value, depth, binary)
        if _sql_primitive(value):
            return value
        return self.omit


def _sql_primitive(value: object) -> bool:
    return (
        value is None
        or type(value) in (bool, int)
        or (type(value) is float and math.isfinite(value))
    )


def _compressed_text(stripped: str) -> bool:
    if len(stripped) >= _BASE64_HEADER_LENGTH and stripped.startswith(
        ("H4s", "eA", "eF", "eJ", "eN")
    ):
        try:
            header = base64.b64decode(stripped[:_BASE64_HEADER_LENGTH], validate=True)
            return header.startswith(b"\x1f\x8b") or (
                len(header) >= _ZLIB_HEADER_LENGTH
                and header[0] == _ZLIB_MAGIC
                and (header[0] * 256 + header[1]) % 31 == 0
            )
        except (ValueError, binascii.Error):
            pass
    return False


def project_sql_record(
    record: dict[str, object], *, binary_fields: frozenset[str] = frozenset()
) -> dict[str, object]:
    """Project stored data while removing private fields and opaque binary payloads."""
    cleaner = _SqlRecordCleaner(binary_fields)
    return cast(dict[str, object], cleaner.clean(record))

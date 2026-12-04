"""Bounded decoding of stored health payloads."""

from __future__ import annotations

import base64
import binascii
import json
import math
import zlib
from typing import cast

MAX_INFLATED = 16 * 1024 * 1024
MAX_DEPTH = 32
_ZLIB_HEADER_SIZE = 2
_ZLIB_DEFLATE = 0x78


def _inflate(data: bytes, max_size: int) -> bytes:
    try:
        stream = zlib.decompressobj(47)
        result = stream.decompress(data, max_size + 1)
        if len(result) > max_size or stream.unconsumed_tail:
            raise ValueError("Decoded payload exceeds size limit")
        result += stream.flush(max_size + 1 - len(result))
        if len(result) > max_size:
            raise ValueError("Decoded payload exceeds size limit")
        if not stream.eof or stream.unused_data:
            raise ValueError("Invalid compressed payload")
        return result
    except zlib.error as exc:
        raise ValueError("Invalid compressed payload") from exc


def _encoded_bytes(item: str, remaining: int) -> tuple[bytes, bool] | None:
    stripped = item.strip()
    if stripped.startswith(("{", "[")):
        return stripped.encode("utf-8"), False
    if len(stripped) > 4 * ((MAX_INFLATED + 2) // 3):
        raise ValueError("Encoded payload exceeds size limit")
    try:
        raw = base64.b64decode(stripped, validate=True)
    except (ValueError, binascii.Error):
        return None
    if raw.startswith(b"\x1f\x8b") or (
        len(raw) >= _ZLIB_HEADER_SIZE
        and raw[0] == _ZLIB_DEFLATE
        and (raw[0] * 256 + raw[1]) % 31 == 0
    ):
        return _inflate(raw, remaining), True
    return None


def _decode_string(item: str, depth: int, remaining: list[int], *, recursive: bool) -> object:
    encoded = _encoded_bytes(item, remaining[0])
    if encoded is None:
        return item
    raw, compressed = encoded
    remaining[0] -= len(raw)
    if remaining[0] < 0:
        raise ValueError("Decoded payload exceeds size limit")
    try:
        parsed = cast("object", json.loads(raw))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        if depth and not compressed:
            return item
        raise ValueError("Invalid JSON payload") from exc
    return _decode(parsed, depth + 1, remaining, recursive=recursive)


def _decode(item: object, depth: int, remaining: list[int], *, recursive: bool) -> object:
    if depth > MAX_DEPTH:
        raise ValueError("Payload nesting exceeds limit")
    if isinstance(item, (dict, list)):
        return _decode_collection(
            cast("dict[object, object] | list[object]", item), depth, remaining, recursive=recursive
        )
    if isinstance(item, bytes):
        raise ValueError("Binary payload cannot be decoded as JSON")
    if isinstance(item, float) and not math.isfinite(item):
        raise ValueError("Payload contains a non-finite number")
    if isinstance(item, str):
        return _decode_string(item, depth, remaining, recursive=recursive)
    return item


def _decode_collection(
    item: dict[object, object] | list[object], depth: int, remaining: list[int], *, recursive: bool
) -> object:
    if isinstance(item, dict):
        return (
            {k: _decode(v, depth + 1, remaining, recursive=recursive) for k, v in item.items()}
            if recursive
            else item
        )
    return (
        [_decode(v, depth + 1, remaining, recursive=recursive) for v in item] if recursive else item
    )


def decode_payload(
    value: object, *, max_size: int = MAX_INFLATED, recursive: bool = True
) -> object:
    """Decode nested JSON and compressed JSON, without inspecting external resources."""
    if type(max_size) is not int or not 0 < max_size <= MAX_INFLATED:
        raise ValueError("Invalid decoded size limit")
    try:
        return _decode(value, 0, [max_size], recursive=recursive)
    except RecursionError as exc:
        raise ValueError("Payload nesting exceeds limit") from exc

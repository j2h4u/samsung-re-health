"""Bounded decoding of stored health payloads."""

from __future__ import annotations

import base64
import binascii
import json
import math
import zlib
from typing import Any

MAX_INFLATED = 16 * 1024 * 1024
MAX_DEPTH = 32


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


def decode_payload(value: Any, *, max_size: int = MAX_INFLATED, recursive: bool = True) -> Any:
    """Decode nested JSON and compressed JSON, without inspecting external resources."""
    if type(max_size) is not int or not 0 < max_size <= MAX_INFLATED:
        raise ValueError("Invalid decoded size limit")
    remaining = max_size

    def decode(item: Any, depth: int) -> Any:
        nonlocal remaining
        if depth > MAX_DEPTH:
            raise ValueError("Payload nesting exceeds limit")
        if isinstance(item, dict):
            return {k: decode(v, depth + 1) for k, v in item.items()} if recursive else item
        if isinstance(item, list):
            return [decode(v, depth + 1) for v in item] if recursive else item
        if isinstance(item, bytes):
            raise ValueError("Binary payload cannot be decoded as JSON")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("Payload contains a non-finite number")
        if not isinstance(item, str):
            return item
        stripped = item.strip()
        compressed = False
        if stripped.startswith(("{", "[")):
            raw = stripped.encode("utf-8")
        else:
            if len(stripped) > 4 * ((MAX_INFLATED + 2) // 3):
                raise ValueError("Encoded payload exceeds size limit")
            try:
                raw = base64.b64decode(stripped, validate=True)
            except (ValueError, binascii.Error):
                return item
            if raw.startswith(b"\x1f\x8b") or (
                len(raw) >= 2 and raw[0] == 0x78 and (raw[0] * 256 + raw[1]) % 31 == 0
            ):
                compressed = True
                raw = _inflate(raw, remaining)
            else:
                return item
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("Decoded payload exceeds size limit")
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            if depth and not compressed:
                return item
            raise ValueError("Invalid JSON payload") from exc
        return decode(parsed, depth + 1)

    try:
        return decode(value, 0)
    except RecursionError as exc:
        raise ValueError("Payload nesting exceeds limit") from exc

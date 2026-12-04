"""Resolve explicit manifest names using Samsung's metadata service."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal, cast

import httpx

from .exceptions import SamsungHealthCloudError

_ERS = "https://ers.samsungcloud.com/ers/v1/endpoints"
_API = "https://api.samsungcloud.com"
_MANIFESTS = f"{_API}/shealth/v1/manifest/get?app_id=1y90e30264&meta_only="
_NAME = re.compile(r"com\.samsung\.(?:health|shealth)(?:\.[a-z0-9_]+)+\Z")
_DEVICE_HEADERS = frozenset(
    {
        "x-sc-device-model",
        "x-sc-os-type",
        "x-sc-os-version",
        "x-sc-network-mcc",
        "x-sc-network-mnc",
        "x-sc-device-csc",
        "x-sc-device-cc",
    }
)
DEFAULT_DEVICE_HEADERS = {
    "x-sc-device-model": "SM-S921B",
    "x-sc-os-type": "android",
    "x-sc-os-version": "35",
    "x-sc-network-mcc": "401",
    "x-sc-network-mnc": "20",
    "x-sc-device-csc": "SKZ",
    "x-sc-device-cc": "KAZ",
}
MAX_MANIFEST_NAMES = 1000
_BATCH = 100
_MAX_RESPONSE = 1024 * 1024
_MAX_NAME_LENGTH = 255
_TIMEOUT = {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}


def valid_manifest_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and len(name) <= _MAX_NAME_LENGTH
        and _NAME.fullmatch(name) is not None
    )


@dataclass(frozen=True, slots=True)
class Manifest:
    manifest_id: str
    schema_revision: int
    manifest_version: int
    push_id: str
    parent: str | None


@dataclass(frozen=True, slots=True)
class ResolutionEntry:
    name: str
    status: Literal["resolved", "missing", "conflicting"]
    manifest: Manifest | None


@dataclass(frozen=True, slots=True)
class Resolution:
    entries: tuple[ResolutionEntry, ...]


def _nonnegative_integer(value: object) -> bool:
    return type(value) is int and value >= 0


def _valid_parent(parent: object) -> bool:
    return parent is None or (isinstance(parent, str) and _NAME.fullmatch(parent) is not None)


def _manifest(row: object, names: set[str]) -> Manifest:
    if not isinstance(row, dict):
        raise SamsungHealthCloudError("metadata response contains an unexpected manifest")
    fields = cast("dict[object, object]", row)
    name = fields.get("manifest_id")
    if not isinstance(name, str) or name not in names:
        raise SamsungHealthCloudError("metadata response contains an unexpected manifest")
    revision, version = fields.get("manifest_cn"), fields.get("manifest_ver")
    push_id, parent = fields.get("push_id"), fields.get("parent")
    if not _nonnegative_integer(revision) or not _nonnegative_integer(version):
        raise SamsungHealthCloudError("metadata response contains invalid manifest fields")
    if not isinstance(push_id, str) or not push_id:
        raise SamsungHealthCloudError("metadata response contains invalid manifest fields")
    if not _valid_parent(parent):
        raise SamsungHealthCloudError("metadata response contains invalid manifest fields")
    return Manifest(
        name, cast("int", revision), cast("int", version), push_id, cast("str | None", parent)
    )


def _combine(names: tuple[str, ...], rows: list[object]) -> Resolution:
    found: dict[str, set[Manifest]] = {name: set() for name in names}
    requested = set(names)
    for row in rows:
        manifest = _manifest(row, requested)
        found[manifest.manifest_id].add(manifest)
    entries: list[ResolutionEntry] = []
    for name in names:
        candidates = found[name]
        if not candidates:
            entries.append(ResolutionEntry(name, "missing", None))
        elif len(candidates) > 1:
            entries.append(ResolutionEntry(name, "conflicting", None))
        else:
            entries.append(ResolutionEntry(name, "resolved", next(iter(candidates))))
    return Resolution(tuple(entries))


class ManifestResolver:
    def __init__(self, client: httpx.Client, *, authorization: str, device_headers: dict[str, str]):
        if not isinstance(authorization, str) or not authorization:
            raise ValueError("metadata authorization is required")
        if set(device_headers) != _DEVICE_HEADERS or any(
            not isinstance(value, str) or not value for value in device_headers.values()
        ):
            raise ValueError("invalid ERS device headers")
        self._client = client
        self._authorization = authorization
        self._device_headers = dict(device_headers)

    def _request(
        self, method: str, url: str, *, headers: dict[str, str], body: object = None
    ) -> dict[str, object]:
        try:
            deadline = time.monotonic() + 30
            request = httpx.Request(
                method, url, headers=headers, json=body, extensions={"timeout": _TIMEOUT}
            )
            response = self._client.send(request, auth=None, follow_redirects=False, stream=True)
            try:
                if response.status_code != HTTPStatus.OK or response.history:
                    raise SamsungHealthCloudError("metadata service request failed")
                content = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() > deadline:
                        raise SamsungHealthCloudError("metadata service request timed out")
                    content.extend(chunk)
                    if len(content) > _MAX_RESPONSE:
                        raise SamsungHealthCloudError("metadata service response too large")
            finally:
                response.close()
            payload = cast("object", json.loads(content))
            if not isinstance(payload, dict):
                raise SamsungHealthCloudError("metadata service response invalid")
            return cast("dict[str, object]", payload)
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise SamsungHealthCloudError("metadata service request failed") from None

    def full_manifests(self, names: list[str]) -> object:
        """Fetch full manifest rows using the resolver's authenticated connection."""
        payload = self._request(
            "POST",
            _MANIFESTS + "false",
            headers={"Authorization": self._authorization},
            body={"manifest_ids": names},
        )
        return payload.get("list")

    def resolve(self, names: list[str] | tuple[str, ...] | set[str]) -> Resolution:
        if (
            not names
            or len(names) > MAX_MANIFEST_NAMES
            or any(not valid_manifest_name(name) for name in names)
        ):
            raise ValueError("invalid manifest names")
        requested = tuple(sorted(set(names)))
        endpoint = self._request(
            "GET", _ERS, headers={"x-sc-app-id": "1y90e30264", **self._device_headers}
        )
        if endpoint.get("default") != _API:
            raise SamsungHealthCloudError("ERS returned an unexpected endpoint")
        entries: list[ResolutionEntry] = []
        for offset in range(0, len(requested), _BATCH):
            batch = requested[offset : offset + _BATCH]
            payload = self._request(
                "POST",
                _MANIFESTS + "true",
                headers={"Authorization": self._authorization},
                body={"manifest_ids": batch},
            )
            rows = payload.get("list")
            if not isinstance(rows, list):
                raise SamsungHealthCloudError("metadata response contains no manifests")
            entries.extend(_combine(batch, cast("list[object]", rows)).entries)
        return Resolution(tuple(entries))

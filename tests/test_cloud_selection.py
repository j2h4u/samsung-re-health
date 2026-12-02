from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict, Unpack

import httpx
import pytest

from samsung_health_cloud import cloud_operations as cloud
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.data import CloudDataClient
from samsung_health_cloud.exceptions import SamsungHealthCloudError, UsageError
from samsung_health_cloud.service import SamsungHealthService
from samsung_health_cloud.state import HealthState
from samsung_health_cloud.sync import SyncResult

SYNTHETIC_AUTHORIZATION = "synthetic"


class SyncOptions(TypedDict):
    force: bool
    max_age_ms: int


@pytest.fixture
def manifests() -> list[ManifestInfo]:
    return [
        ManifestInfo("com.samsung.health.sleep", 1, 1),
        ManifestInfo("com.samsung.health.weight", 1, 1),
        ManifestInfo("com.samsung.health.other", 1, 1),
    ]


@pytest.fixture
def http_client() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("night", ["com.samsung.health.sleep"]),
        ("distance", []),
        ("workout", []),
        ("weight", ["com.samsung.health.weight"]),
    ],
)
def test_analysis_manifests_selects_expected_streams(
    manifests: list[ManifestInfo], query: str, expected: list[str]
) -> None:
    assert [item.manifest_id for item in cloud.analysis_manifests(query, manifests)] == expected


@pytest.mark.parametrize(
    "selection",
    [
        ("weight", False, ["com.samsung.health.weight"]),
        (
            None,
            True,
            ["com.samsung.health.sleep", "com.samsung.health.weight", "com.samsung.health.other"],
        ),
        (None, False, ["com.samsung.health.sleep", "com.samsung.health.weight"]),
    ],
)
def test_sdk_sync_selects_streams_and_passes_force(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    http_client: httpx.Client,
    manifests: list[ManifestInfo],
    selection: tuple[str | None, bool, list[str]],
) -> None:
    manifest_id, all_types, expected = selection
    service = SamsungHealthService.__new__(SamsungHealthService)
    cache = HealthCache(tmp_path / "cache.sqlite3")
    config = HealthConfig(cache_path=tmp_path / "cache.sqlite3")
    monkeypatch.setattr(
        service, "initialize", lambda: HealthState(cloud_token=SYNTHETIC_AUTHORIZATION)
    )
    monkeypatch.setattr(cache, "load", lambda: manifests)
    selected: list[ManifestInfo] = []

    def sync(
        received_cache: HealthCache,
        data: CloudDataClient,
        authorization: str,
        targets: list[ManifestInfo],
        **options: Unpack[SyncOptions],
    ) -> SyncResult:
        assert received_cache is cache
        assert data.client is http_client
        assert authorization == SYNTHETIC_AUTHORIZATION
        assert options == {"force": True, "max_age_ms": 0}
        selected.extend(targets)
        return {
            "synced_manifests": len(targets),
            "bootstrapped_manifests": 0,
            "event_pages": 0,
            "skipped_fresh": 0,
            "failed_manifests": 0,
            "unavailable_manifests": 0,
            "fetched_records": 0,
            "written_records": 0,
            "pruned_records": 0,
            "errors": [],
        }

    monkeypatch.setattr(cloud, "sync_manifests", sync)
    result = cloud.sdk_sync(service, cache, http_client, config, manifest_id, all_types, True)
    assert result["synced_manifests"] == len(expected)
    assert [item.manifest_id for item in selected] == expected


def test_sdk_sync_rejects_conflicting_selection_before_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, http_client: httpx.Client
) -> None:
    service = SamsungHealthService.__new__(SamsungHealthService)
    called: list[bool] = []

    def initialize() -> HealthState:
        called.append(True)
        return HealthState()

    monkeypatch.setattr(service, "initialize", initialize)
    with pytest.raises(UsageError, match="cannot combine"):
        cloud.sdk_sync(
            service,
            HealthCache(tmp_path / "cache"),
            http_client,
            HealthConfig(),
            "weight",
            True,
            False,
        )
    assert not called


def test_sdk_sync_rejects_empty_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, http_client: httpx.Client
) -> None:
    service = SamsungHealthService.__new__(SamsungHealthService)
    cache = HealthCache(tmp_path / "cache")
    monkeypatch.setattr(
        service, "initialize", lambda: HealthState(cloud_token=SYNTHETIC_AUTHORIZATION)
    )
    monkeypatch.setattr(cache, "load", list)
    with pytest.raises(SamsungHealthCloudError, match="catalog is empty"):
        cloud.sdk_sync(service, cache, http_client, HealthConfig(), None, False, False)


def test_sdk_sync_falls_back_when_no_core_streams(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    http_client: httpx.Client,
    manifests: list[ManifestInfo],
) -> None:
    service = SamsungHealthService.__new__(SamsungHealthService)
    cache = HealthCache(tmp_path / "cache")
    monkeypatch.setattr(
        service, "initialize", lambda: HealthState(cloud_token=SYNTHETIC_AUTHORIZATION)
    )
    monkeypatch.setattr(cache, "load", lambda: manifests[2:])
    selected: list[ManifestInfo] = []

    def sync(
        _cache: HealthCache,
        _data: CloudDataClient,
        _authorization: str,
        targets: list[ManifestInfo],
        *,
        force: bool,
        max_age_ms: int,
    ) -> SyncResult:
        assert force is False and max_age_ms == 0
        selected.extend(targets)
        return {
            "synced_manifests": len(targets),
            "bootstrapped_manifests": 0,
            "event_pages": 0,
            "skipped_fresh": 0,
            "failed_manifests": 0,
            "unavailable_manifests": 0,
            "fetched_records": 0,
            "written_records": 0,
            "pruned_records": 0,
            "errors": [],
        }

    monkeypatch.setattr(cloud, "sync_manifests", sync)
    cloud.sdk_sync(service, cache, http_client, HealthConfig(), None, False, False)
    assert selected == manifests[2:]

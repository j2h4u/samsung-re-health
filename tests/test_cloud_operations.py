from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from samsung_health_cloud import cloud_operations
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.exceptions import UsageError


def test_worker_sync_uses_all_types_budget_and_existing_locks(monkeypatch, tmp_path):
    manifests = [
        ManifestInfo("com.samsung.health.weight", 1, 1),
        ManifestInfo("com.samsung.health.sleep", 1, 1),
    ]
    events = []

    class Cache:
        def __init__(self, path):
            assert path == tmp_path / "cache"

        def sync_lock(self):
            events.append("lock")
            return nullcontext()

        def load(self):
            return manifests

    class Service:
        def __init__(self, **kwargs):
            pass

        def initialize(self):
            return SimpleNamespace(cloud_token="token")

    class Data:
        def __init__(self, http, *, profile, download_budget_bytes):
            assert download_budget_bytes == 512 * 1024**2
            self.downloaded_bytes = 7

    def sync(cache, data, token, selected, **kwargs):
        assert token == "token"
        assert selected == manifests
        assert kwargs["max_age_ms"] == 0
        events.append("sync")
        return {"failed_manifests": 0}

    monkeypatch.setattr(cloud_operations, "HealthCache", Cache)
    monkeypatch.setattr(cloud_operations, "SamsungHealthService", Service)
    monkeypatch.setattr(cloud_operations, "CloudDataClient", Data)
    monkeypatch.setattr(cloud_operations, "sync_manifests", sync)
    config = HealthConfig(
        cache_path=tmp_path / "cache",
        state_path=tmp_path / "state",
        master_state_path=tmp_path / "master",
    )
    result = cloud_operations.synchronize(config, all_types=True, max_download_mib=512)
    assert result == {"failed_manifests": 0, "downloaded_bytes": 7}
    assert events == ["lock", "sync"]


def test_worker_rejects_invalid_budget_before_connecting(tmp_path):
    config = HealthConfig(cache_path=tmp_path / "cache")
    with pytest.raises(UsageError, match="must be positive"):
        cloud_operations.synchronize(config, all_types=True, max_download_mib=0)

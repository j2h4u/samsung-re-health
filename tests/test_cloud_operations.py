import pathlib
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from samsung_health_cloud import cloud_operations
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.data import CloudDataClient
from samsung_health_cloud.exceptions import UsageError
from samsung_health_cloud.models import DeviceProfile


def test_worker_sync_uses_all_types_budget_and_existing_locks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
):
    manifests = [
        ManifestInfo("com.samsung.health.weight", 1, 1),
        ManifestInfo("com.samsung.health.sleep", 1, 1),
    ]
    events = []

    class Cache:
        def __init__(self, path: pathlib.Path):
            assert path == tmp_path / "cache"

        def sync_lock(self):
            events.append("lock")
            return nullcontext()

        def load(self):
            return manifests

    class Service:
        def __init__(self, **kwargs: object):
            pass

        def initialize(self):
            # S106: fixed synthetic token is returned by this local service stub.
            return SimpleNamespace(cloud_token="token")  # noqa: S106

    class Data:
        # ARG002: production supplies these keyword arguments; this stub only checks budget.
        def __init__(
            self,
            http: httpx.Client,  # noqa: ARG002
            *,
            profile: DeviceProfile,  # noqa: ARG002
            download_budget_bytes: int,
        ):
            assert download_budget_bytes == 512 * 1024**2
            self.downloaded_bytes = 7

    # PLR0913: mirrors sync_manifests' keyword protocol for this stub.
    def sync(  # noqa: PLR0913
        cache: HealthCache,
        data: CloudDataClient,
        token: str,
        selected: list[ManifestInfo],
        *,
        force: bool,  # noqa: ARG001
        max_age_ms: int,
        run_id: str | None,  # noqa: ARG001
    ):
        # ARG001: required keyword-compatible sync_manifests callback parameters.
        _ = (cache, data)
        # S105: expected value from the synthetic service stub.
        assert token == "token"  # noqa: S105
        assert selected == manifests
        assert max_age_ms == 0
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


def test_worker_rejects_invalid_budget_before_connecting(tmp_path: pathlib.Path):
    config = HealthConfig(cache_path=tmp_path / "cache")
    with pytest.raises(UsageError, match="must be positive"):
        cloud_operations.synchronize(config, all_types=True, max_download_mib=0)

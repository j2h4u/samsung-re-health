from pathlib import Path

import pytest

from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
from samsung_health_cloud.exceptions import SamsungHealthCloudError


def test_empty_home_reports_missing_catalog_and_keeps_local_operations(tmp_path: Path):
    config = HealthConfig(
        master_state_path=tmp_path / "master.json",
        state_path=tmp_path / "state.json",
        cache_path=tmp_path / "health.sqlite3",
        catalog_path=tmp_path / "manifests.json",
    )
    with SamsungHealthLocalClient(config=config) as client:
        with pytest.raises(SamsungHealthCloudError, match="catalog"):
            client.types()
        assert client.doctor()["catalog_present"] is False
        assert client.doctor()["catalog_count"] == 0
        assert client.inventory()["records"] == 0
        client.analyze("sleep")

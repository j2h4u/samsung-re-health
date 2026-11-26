"""Provide synthetic published metadata for tests that resolve types."""

import pytest

from samsung_health_cloud.catalog import CatalogStore, ManifestInfo


@pytest.fixture(autouse=True)
def published_catalog(tmp_path_factory, monkeypatch):
    names = [
        "com.samsung.health.sleep", "com.samsung.health.sleep_stage",
        "com.samsung.health.heart_rate", "com.samsung.health.oxygen_saturation",
        "com.samsung.shealth.step_daily_trend", "com.samsung.health.exercise",
        "com.samsung.health.weight", "com.samsung.health.blood_glucose",
        "com.samsung.health.blood_pressure", "com.samsung.health.water_intake",
    ]
    path = tmp_path_factory.mktemp("published") / "catalog.json"
    CatalogStore(path).save([ManifestInfo(name, 1, 1) for name in names])
    monkeypatch.setenv("SAMSUNG_HEALTH_CATALOG", str(path))

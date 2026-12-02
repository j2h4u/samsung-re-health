"""Keep default client and CLI cache paths inside each test's temporary directory."""

from contextlib import closing
from pathlib import Path

import pytest

from samsung_health_cloud.cache import HealthCache

NAMES = [
    "com.samsung.health.sleep",
    "com.samsung.health.sleep_stage",
    "com.samsung.health.heart_rate",
    "com.samsung.health.oxygen_saturation",
    "com.samsung.shealth.step_daily_trend",
    "com.samsung.health.exercise",
    "com.samsung.health.weight",
    "com.samsung.health.blood_glucose",
    "com.samsung.health.blood_pressure",
    "com.samsung.health.water_intake",
]


def seed_published_catalog(cache_path: str | Path) -> None:
    cache = HealthCache(Path(cache_path))
    with closing(cache._connect()) as db, db:
        db.executemany(
            "INSERT INTO manifests VALUES (?, ?, ?, ?)",
            [(name, 1, 1, "") for name in NAMES],
        )


@pytest.fixture(autouse=True)
def isolated_default_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAMSUNG_ACCOUNT_MASTER_STATE", str(tmp_path / "master.json"))
    monkeypatch.setenv("SAMSUNG_HEALTH_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("SAMSUNG_HEALTH_CACHE", str(tmp_path / "default-cache.sqlite3"))


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    integration_dir = Path(__file__).parent / "integration"
    for item in items:
        if item.path.is_relative_to(integration_dir):
            item.add_marker(pytest.mark.integration)

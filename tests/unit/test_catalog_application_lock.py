from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest

from samsung_health_cloud import catalog_application
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog_application import DiscoveryRequest


@pytest.mark.parametrize("query", [None, "heart"])
def test_discovery_inventory_holds_publication_lock_for_entire_operation(
    monkeypatch: pytest.MonkeyPatch, query: str | None
):
    class Cache:
        locked = False

        @contextmanager
        def publication_lock(self):
            assert not self.locked
            self.locked = True
            try:
                yield
            finally:
                self.locked = False

    cache = Cache()

    def inventory(current_cache: Cache, _manifest_id: str | None):
        assert current_cache.locked
        return {"records": 0}

    def discover(current_cache: Cache, *_args: object, **_kwargs: object):
        assert current_cache.locked
        return {"found": True}

    monkeypatch.setattr(catalog_application, "inventory", inventory)
    monkeypatch.setattr(catalog_application, "discover", discover)
    result = catalog_application.discovery_inventory(
        cast(HealthCache, cache), Path("cache"), False, DiscoveryRequest(query=query)
    )
    assert result == ({"found": True} if query else {"records": 0, "discovery": {"found": True}})
    assert not cache.locked

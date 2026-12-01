from contextlib import contextmanager

import pytest

from samsung_health_cloud import catalog_application


@pytest.mark.parametrize("query", [None, "heart"])
def test_discovery_inventory_holds_publication_lock_for_entire_operation(monkeypatch, query):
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

    def inventory(current_cache, manifest_id):
        assert current_cache.locked
        return {"records": 0}

    def discover(current_cache, *args, **kwargs):
        assert current_cache.locked
        return {"found": True}

    monkeypatch.setattr(catalog_application, "inventory", inventory)
    monkeypatch.setattr(catalog_application, "discover", discover)
    result = catalog_application.discovery_inventory(cache, None, False, query=query)
    assert result == ({"found": True} if query else {"records": 0, "discovery": {"found": True}})
    assert not cache.locked

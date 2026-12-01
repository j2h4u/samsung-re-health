from contextlib import contextmanager

import pytest

from samsung_health_cloud import cloud_operations, local_operations


def test_cache_operation_keeps_lock_for_caller_and_releases_on_error(monkeypatch):
    events = []

    class Cache:
        def __init__(self, path):
            events.append(("cache", path))

        @contextmanager
        def sync_lock(self):
            events.append("lock")
            try:
                yield
            finally:
                events.append("unlock")

    monkeypatch.setattr(local_operations, "HealthCache", Cache)
    with pytest.raises(ValueError), local_operations.cache_operation("cache", "sync"):
        events.append("operation")
        raise ValueError()
    assert events == [("cache", "cache"), "lock", "operation", "unlock"]


def test_online_session_orders_auth_data_catalog_and_closes(monkeypatch):
    events = []

    class Http:
        def __init__(self, **kwargs):
            events.append("http")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            events.append("close")

    class Cache:
        def __init__(self, path):
            events.append("cache")

        def load(self):
            events.append("catalog")
            return ["manifest"]

    class Service:
        def initialize(self):
            events.append("auth")
            return "state"

    monkeypatch.setattr(cloud_operations.httpx, "Client", Http)
    monkeypatch.setattr(cloud_operations, "master_state_for_consumption", lambda path: path)
    monkeypatch.setattr(cloud_operations, "cloud_service", lambda *args: Service())
    monkeypatch.setattr(
        cloud_operations, "cloud_data_client", lambda *args: events.append("data") or "data"
    )
    monkeypatch.setattr(cloud_operations, "HealthCache", Cache)
    with cloud_operations.online_session(
        None, "master", None, "cache", None, data=True, catalog=True
    ) as result:
        assert result[0:2] == ("state", "data")
        assert result[3] == ["manifest"]
        events.append("operation")
    assert events == ["http", "auth", "data", "cache", "catalog", "operation", "close"]


def test_shared_status_preserves_read_order_and_probes_after_snapshot():
    events = []

    class Cache:
        @contextmanager
        def publication_lock(self):
            events.append("lock")
            yield
            events.append("unlock")

        def global_inventory(self):
            events.append("summary")
            return {"records": 2}

        def all_sync_status(self):
            events.append("states")
            return []

        def sync_in_progress(self):
            events.append("probe")
            return False

    cache = Cache()
    assert local_operations.refresh_status(cache)["sync_in_progress"] is False
    assert events == ["lock", "summary", "states", "unlock", "probe"]
    events.clear()
    local_operations.cache_status(cache, statuses_first=True)
    assert events == ["lock", "states", "summary", "unlock"]

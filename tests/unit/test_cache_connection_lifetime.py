import sqlite3

import pytest

from samsung_health_cloud.cache import HealthCache


def test_cache_closes_connections_and_rolls_back_failed_write(tmp_path, monkeypatch):
    connections = []
    connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def tracked_connect(*args, **kwargs):
        db = connect(*args, **kwargs, factory=TrackedConnection)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    cache = HealthCache(tmp_path / "cache.sqlite3")
    cache.upsert_documents("test", [{"data": {"datauuid": "saved"}}])

    def broken_envelopes():
        yield {"data": {"datauuid": "rolled-back"}}
        raise ValueError("failed batch")

    with pytest.raises(ValueError, match="failed batch"):
        cache.upsert_documents("test", broken_envelopes())

    assert cache.total_records("test") == 1
    assert all(db.closed for db in connections)


def test_cache_closes_connection_when_setup_fails(tmp_path, monkeypatch):
    cache = HealthCache(tmp_path / "cache.sqlite3")
    connections = []
    connect = sqlite3.connect

    class BrokenConnection(sqlite3.Connection):
        closed = False

        def execute(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("setup failed")

        def close(self):
            self.closed = True
            super().close()

    def broken_connect(*args, **kwargs):
        db = connect(*args, **kwargs, factory=BrokenConnection)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", broken_connect)
    with pytest.raises(sqlite3.OperationalError, match="setup failed"):
        cache._connect()
    assert connections[0].closed

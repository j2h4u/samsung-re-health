import pathlib
import sqlite3
from collections.abc import Iterator

import pytest

from samsung_health_cloud.cache import HealthCache


def test_cache_closes_connections_and_rolls_back_failed_write(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    connections = []
    connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def tracked_connect(
        database: str | pathlib.Path, *, timeout: float = 5.0, uri: bool = False
    ) -> TrackedConnection:
        db = connect(database, timeout=timeout, uri=uri, factory=TrackedConnection)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    cache = HealthCache(tmp_path / "cache.sqlite3")
    cache.upsert_documents("test", [{"data": {"datauuid": "saved"}}])

    def broken_envelopes() -> Iterator[dict[str, object]]:
        envelope: dict[str, object] = {"data": {"datauuid": "rolled-back"}}
        yield envelope
        raise ValueError("failed batch")

    with pytest.raises(ValueError, match="failed batch"):
        cache.upsert_documents("test", broken_envelopes())

    assert cache.total_records("test") == 1
    assert all(db.closed for db in connections)


def test_cache_closes_connection_when_setup_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    cache = HealthCache(tmp_path / "cache.sqlite3")
    connections = []
    connect = sqlite3.connect

    class BrokenConnection(sqlite3.Connection):
        closed = False

        def execute(self, *_args: object, **_kwargs: object) -> sqlite3.Cursor:
            raise sqlite3.OperationalError("setup failed")

        def close(self):
            self.closed = True
            super().close()

    def broken_connect(
        database: str | pathlib.Path, *, timeout: float = 5.0, uri: bool = False
    ) -> BrokenConnection:
        db = connect(database, timeout=timeout, uri=uri, factory=BrokenConnection)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", broken_connect)
    with pytest.raises(sqlite3.OperationalError, match="setup failed"):
        cache._connect()
    assert connections[0].closed

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from samsung_health_cloud.cache import HealthCache


def _sqlite_row(value: object) -> tuple[object, ...]:
    if not isinstance(value, tuple):
        raise AssertionError("SQLite rows must be tuples")
    return cast("tuple[object, ...]", value)


def _sqlite_rows(cursor: sqlite3.Cursor) -> list[tuple[object, ...]]:
    raw_rows: object = cast("object", cursor.fetchall())
    if not isinstance(raw_rows, list):
        raise AssertionError("SQLite fetchall must return a list")
    rows: list[tuple[object, ...]] = []
    for raw_row in raw_rows:
        rows.append(_sqlite_row(raw_row))
    return rows


def envelope(
    uuid: str,
    *,
    start: int,
    end: int | None = None,
    update: int | None = None,
    **values: object,
) -> dict[str, object]:
    data = {
        "datauuid": uuid,
        "start_time": start,
        "update_time": update or start,
        **values,
    }
    if end is not None:
        data["end_time"] = end
    return {"data": data, "files": [], "downloadUrls": [], "needToDecrypt": False}


def test_upsert_replaces_same_cloud_document_and_keeps_database_private(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.upsert_documents("com.samsung.health.step_count", [envelope("one", start=1000, count=10)])
    cache.upsert_documents(
        "com.samsung.health.step_count",
        [envelope("one", start=1000, update=2000, count=25)],
    )

    rows = cache.records("com.samsung.health.step_count", since_ms=0, until_ms=3000)

    assert [row["count"] for row in rows] == [25]
    assert (tmp_path / "health.sqlite3").stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(tmp_path / "health.sqlite3")) as db, db:
        columns: set[str] = set()
        for row in _sqlite_rows(db.execute("PRAGMA table_info(documents)")):
            name = row[1]
            assert isinstance(name, str)
            columns.add(name)
        assert "data_json" not in columns
        envelope_row: object = cast(
            "object", db.execute("SELECT envelope_json FROM documents").fetchone()
        )
        assert envelope_row is not None
        envelope_json = _sqlite_row(envelope_row)[0]
        assert isinstance(envelope_json, str)
        assert '"count":25' in envelope_json


def test_data_reads_and_fallback_ids_use_envelope_data(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    first = {"data": {"datauuid": "doc", "start_time": 1000, "value": 1}, "extra": "before"}
    changed = {"data": {"datauuid": "doc", "start_time": 1000, "value": 2}, "extra": "before"}
    fallback = {"data": {"start_time": 1000, "value": 1}, "extra": "before"}

    assert cache.document_id(fallback) == cache.document_id({**fallback, "extra": "after"})
    assert cache.upsert_documents("manifest", [first]) == 1
    assert cache.upsert_documents("manifest", [changed]) == 1
    assert cache.records("manifest", since_ms=0, until_ms=2000) == [changed["data"]]
    assert cache.manifest_inventory("manifest")["fields"] == ["datauuid", "start_time", "value"]
    envelope_only = {**changed, "extra": "after"}
    assert cache.upsert_documents("manifest", [envelope_only]) == 1
    assert cache.records("manifest", since_ms=0, until_ms=2000) == [changed["data"]]


def test_records_are_filtered_by_overlap_and_sorted_chronologically(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.upsert_documents(
        "com.samsung.health.sleep",
        [
            envelope("late", start=3000, end=5000),
            envelope("early", start=1000, end=2500),
            envelope("outside", start=6000, end=7000),
        ],
    )

    rows = cache.records("com.samsung.health.sleep", since_ms=2000, until_ms=5500)

    assert [row["datauuid"] for row in rows] == ["early", "late"]


def test_sync_metadata_tracks_freshness_without_storing_tokens(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.mark_synced(
        "com.samsung.health.sleep", schema_revision=18, synced_at=1234, record_count=7
    )

    status = cache.sync_status("com.samsung.health.sleep")

    assert status == {
        "last_sync_ms": 1234,
        "schema_revision": 18,
        "record_count": 7,
        "error": None,
        "unfinished": 0,
    }
    with closing(sqlite3.connect(tmp_path / "health.sqlite3")) as db, db:
        schema_parts = []
        for row in _sqlite_rows(db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")):
            statement = row[0]
            assert isinstance(statement, str)
            schema_parts.append(statement)
        schema = " ".join(schema_parts)
    assert "authorization" not in schema.lower()
    assert "cloud_token" not in schema.lower()


def test_global_inventory_and_legacy_migration(tmp_path: Path):
    path = tmp_path / "health.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE documents (
            manifest_id TEXT NOT NULL, document_id TEXT NOT NULL,
            start_time INTEGER, end_time INTEGER, create_time INTEGER, update_time INTEGER,
            envelope_json TEXT NOT NULL,
            need_to_decrypt INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (manifest_id, document_id)
        )""")
        db.executemany(
            "INSERT INTO documents (manifest_id, document_id, envelope_json, need_to_decrypt) VALUES (?, ?, ?, ?)",
            [
                ("a", "1", '{"data":{},"files":[{}],"downloadUrls":[]}', 1),
                ("a", "2", '{"data":{},"files":[],"downloadUrls":[{}]}', 0),
                ("b", "3", '{"data":{},"files":[],"downloadUrls":[]}', 1),
            ],
        )

    cache = HealthCache(path)
    assert cache.global_inventory() == {
        "manifests_with_records": 2,
        "records": 3,
        "encrypted_records": 2,
        "records_with_files": 1,
        "records_with_download_urls": 1,
    }
    with closing(sqlite3.connect(path)) as db, db:
        columns = []
        for row in _sqlite_rows(db.execute("PRAGMA index_info(documents_inventory)")):
            name = row[2]
            assert isinstance(name, str)
            columns.append(name)
        assert columns == [
            "manifest_id",
            "need_to_decrypt",
            "has_files",
            "has_download_urls",
        ]
        db.execute("DELETE FROM documents")
    assert cache.global_inventory() == {
        "manifests_with_records": 0,
        "records": 0,
        "encrypted_records": 0,
        "records_with_files": 0,
        "records_with_download_urls": 0,
    }


def test_sync_success_migration_and_legacy_writes(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE sync_state (manifest_id TEXT PRIMARY KEY, schema_revision INTEGER NOT NULL, last_sync_ms INTEGER NOT NULL, record_count INTEGER NOT NULL, error TEXT)"
        )
        db.executemany(
            "INSERT INTO sync_state VALUES (?, 1, ?, 0, ?)",
            [("ok", 10, None), ("failed", 20, "error")],
        )
    with ThreadPoolExecutor(max_workers=4) as pool:
        caches = list(pool.map(lambda _: HealthCache(path), range(4)))
    cache = caches[0]
    assert {
        row["manifest_id"]: row["last_successful_sync_ms"] for row in cache.all_sync_status()
    } == {"ok": 10, "failed": None}
    cache.mark_synced("ok", schema_revision=1, synced_at=30, record_count=0, error="error")
    cache.mark_synced("failed", schema_revision=1, synced_at=40, record_count=0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda c: c.all_sync_status(), caches))
    for rows in results:
        assert {row["manifest_id"]: row["last_successful_sync_ms"] for row in rows} == {
            "ok": 10,
            "failed": 40,
        }
    cache.mark_synced("ok", schema_revision=1, synced_at=50, record_count=0)
    assert {row["manifest_id"]: row["last_successful_sync_ms"] for row in cache.all_sync_status()}[
        "ok"
    ] == 50


def test_sync_in_progress_observes_lock_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import samsung_health_cloud.file_lock as locks

    cache = HealthCache(tmp_path / "health.db")
    lock_path = tmp_path / "health.db.sync.lock"
    assert cache.sync_in_progress() is False
    assert not lock_path.exists()
    with cache.sync_lock():
        assert cache.sync_in_progress() is True
    assert cache.sync_in_progress() is False
    monkeypatch.setattr(locks, "fcntl", None)
    assert cache.sync_in_progress() is None


def test_current_schema_opens_during_writer_transaction(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "health.db"
    cache = HealthCache(path)
    with (
        closing(sqlite3.connect(path)) as writer,
        ThreadPoolExecutor(max_workers=1) as pool,
        cache.publication_lock(exclusive=True),
    ):
        writer.execute("BEGIN IMMEDIATE")
        future = pool.submit(lambda: HealthCache(path).all_sync_status())
        try:
            assert future.result(timeout=2) == []
        finally:
            writer.rollback()


def test_idle_wal_anchor_keeps_readonly_projection_current_and_allows_checkpoint(tmp_path: Path):
    path = tmp_path / "health.sqlite3"
    cache = HealthCache(path)
    with cache.hold_wal_sidecars():
        assert Path(f"{path}-wal").exists()
        assert Path(f"{path}-shm").exists()
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("INSERT INTO manifests VALUES ('com.samsung.health.steps', 1, 1, 'x')")
            writer.commit()
            assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            assert reader.execute("SELECT manifest_id FROM manifests").fetchall() == [
                ("com.samsung.health.steps",)
            ]

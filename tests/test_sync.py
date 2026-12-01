from pathlib import Path

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.sync import CacheSynchronizer

MANIFEST = ManifestInfo("com.samsung.health.step_count", schema_revision=5, manifest_version=4)


def document(doc_id, count=1):
    return {"data": {"datauuid": doc_id, "start_time": 1000, "count": count}}


class FakeDataClient:
    def __init__(self):
        self.calls = []
        self.pages = []

    def list_documents(self, **kwargs):
        self.calls.append(kwargs)
        return self.pages.pop(0)

    def list_events(self, **kwargs):
        return self.list_documents(**kwargs)


def test_snapshot_events_resume_and_keep_legacy_records(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.upsert_documents(MANIFEST.manifest_id, [document("legacy"), document("gone")])
    client = FakeDataClient()
    client.pages = [
        {"documents": [document("one")], "pagingStartedAt": 100, "hasNext": False},
        {
            "updated": [{"id": "one", "document": document("one", 2)}],
            "deleted": [{"id": "gone", "serverPublishedAt": 101, "documentDeletedAt": 101}],
            "checkPoint": 101,
            "hasNext": True,
        },
        {"updated": [], "deleted": [], "checkPoint": 101, "hasNext": False},
    ]
    sync = CacheSynchronizer(cache, client, cloud_authorization="test", now_ms=lambda: 10000)
    result = sync.sync([MANIFEST], force=True)
    assert result["synced_manifests"] == 1
    assert result["bootstrapped_manifests"] == 1
    assert result["event_pages"] == 2
    assert cache.checkpoint(MANIFEST.manifest_id) == 101
    assert {
        r["datauuid"] for r in cache.records(MANIFEST.manifest_id, since_ms=0, until_ms=3000)
    } == {"one", "legacy"}
    assert client.calls[0].get("start_time") is None
    client.pages = [{"updated": [], "deleted": [], "checkPoint": 101, "hasNext": False}]
    result = sync.sync([MANIFEST], force=True)
    assert result["bootstrapped_manifests"] == 0
    assert client.calls[-1]["checkpoint"] == 101


def test_bad_event_page_does_not_advance_checkpoint_or_apply_updates(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.snapshot_page(MANIFEST.manifest_id, MANIFEST.schema_revision, [], 100, None)
    client = FakeDataClient()
    client.pages = [
        {
            "updated": [{"id": "one", "document": document("one")}],
            "deleted": [{"id": "bad"}],
            "checkPoint": 101,
            "hasNext": False,
        }
    ]
    sync = CacheSynchronizer(cache, client, cloud_authorization="test")
    result = sync.sync([MANIFEST], force=True)
    assert result["failed_manifests"] == 1
    assert cache.checkpoint(MANIFEST.manifest_id) == 100
    assert cache.total_records() == 0


def test_snapshot_failure_does_not_establish_checkpoint(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    client = FakeDataClient()
    client.pages = [{"documents": [], "pagingStartedAt": 100, "hasNext": True}]
    sync = CacheSynchronizer(cache, client, cloud_authorization="test")
    result = sync.sync([MANIFEST], force=True)
    assert result["failed_manifests"] == 1
    assert cache.checkpoint(MANIFEST.manifest_id) is None


def test_snapshot_resumes_after_page_failure(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")
    client = FakeDataClient()
    sync = CacheSynchronizer(cache, client, cloud_authorization="test")
    client.pages = [
        {
            "documents": [document("one")],
            "pagingStartedAt": 100,
            "hasNext": True,
            "nextPageToken": "next",
        },
        {"documents": [], "pagingStartedAt": 100, "hasNext": True},
    ]
    assert sync.sync([MANIFEST], force=True)["failed_manifests"] == 1
    assert cache.checkpoint(MANIFEST.manifest_id) is None
    client.pages = [
        {"documents": [document("two")], "pagingStartedAt": 100, "hasNext": False},
        {"updated": [], "deleted": [], "checkPoint": 100, "hasNext": False},
    ]
    assert sync.sync([MANIFEST], force=True)["synced_manifests"] == 1
    assert client.calls[-2]["page_token"] == "next"
    assert cache.total_records() == 2


def test_event_changes_and_checkpoint_roll_back_together(tmp_path: Path):
    import sqlite3

    import pytest

    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.snapshot_page(
        MANIFEST.manifest_id, MANIFEST.schema_revision, [document("old")], 100, None
    )
    with sqlite3.connect(cache.path) as db:
        db.execute(
            "CREATE TRIGGER reject_checkpoint BEFORE INSERT ON sync_checkpoints BEGIN SELECT RAISE(ABORT, 'test'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        cache.apply_events(
            MANIFEST.manifest_id, [document("new")], ["old"], 101, MANIFEST.schema_revision
        )
    assert cache.checkpoint(MANIFEST.manifest_id) == 100
    assert [
        r["datauuid"] for r in cache.records(MANIFEST.manifest_id, since_ms=0, until_ms=3000)
    ] == ["old"]


def test_sync_journal_records_budget_and_shared_run_without_secrets(tmp_path, monkeypatch):
    import json
    import sqlite3

    from samsung_health_cloud.exceptions import DownloadBudgetExceeded

    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    cache = HealthCache(tmp_path / "health.sqlite")

    class BudgetClient:
        downloaded_bytes = 123

        def list_documents(self, **kwargs):
            self.downloaded_bytes += 17
            raise DownloadBudgetExceeded("secret credential")

    sync = CacheSynchronizer(cache, BudgetClient(), cloud_authorization="secret credential")
    assert sync.sync([MANIFEST], force=True)["failed_manifests"] == 1
    with sqlite3.connect(journal) as db:
        rows = db.execute(
            "SELECT event, run_id, outcome, fields FROM events ORDER BY id"
        ).fetchall()
    assert [row[0] for row in rows] == [
        "started",
        "stream_started",
        "budget_exhausted",
        "stream_finished",
        "finished",
    ]
    assert len({row[1] for row in rows}) == 1
    assert rows[-1][2] == "partial"
    assert json.loads(rows[-2][3])["bytes_downloaded"] == 17
    assert "secret credential" not in repr(rows)


def test_cli_sync_journal_captures_failure_before_synchronizer(tmp_path, monkeypatch):
    import argparse
    import sqlite3

    import pytest

    from samsung_health_cloud import cli

    journal = tmp_path / "journal.sqlite"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))

    def fail(_args):
        raise ValueError("secret")

    monkeypatch.setattr(cli, "_dispatch_inner", fail)
    with pytest.raises(ValueError, match="secret"):
        cli._dispatch(argparse.Namespace(command="sync"))
    with sqlite3.connect(journal) as db:
        rows = db.execute(
            "SELECT event, run_id, outcome, fields FROM events ORDER BY id"
        ).fetchall()
    assert [row[0] for row in rows] == ["started", "finished"]
    assert rows[0][1] == rows[1][1]
    assert rows[1][2] == "error"
    assert "secret" not in repr(rows)


def test_each_page_is_committed_before_the_next_request(tmp_path: Path):
    cache = HealthCache(tmp_path / "health.sqlite3")

    class CheckingClient:
        def list_documents(self, **kwargs):
            if kwargs["page_token"] is None:
                return {
                    "documents": [document("snapshot")],
                    "pagingStartedAt": 100,
                    "hasNext": True,
                    "nextPageToken": "next",
                }
            assert cache.snapshot_progress(MANIFEST.manifest_id, MANIFEST.schema_revision) == (
                "next",
                100,
            )
            assert cache.total_records() == 1
            return {"documents": [], "pagingStartedAt": 100, "hasNext": False}

        def list_events(self, **kwargs):
            if kwargs["checkpoint"] == 100:
                assert cache.checkpoint(MANIFEST.manifest_id) == 100
                return {
                    "updated": [{"id": "event", "document": document("event")}],
                    "deleted": [],
                    "checkPoint": 101,
                    "hasNext": True,
                }
            assert kwargs["checkpoint"] == 101
            assert cache.checkpoint(MANIFEST.manifest_id) == 101
            assert cache.total_records() == 2
            return {"updated": [], "deleted": [], "checkPoint": 101, "hasNext": False}

    result = CacheSynchronizer(cache, CheckingClient(), cloud_authorization="test").sync(
        [MANIFEST], force=True
    )
    assert result["synced_manifests"] == 1

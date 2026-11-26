import sqlite3

import pytest

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.exceptions import SamsungHealthCloudError
from samsung_health_cloud.models import ManifestInfo


def seed(cache, manifest):
    with cache._connect() as db:
        db.execute(
            "INSERT INTO manifests VALUES (?, ?, ?, ?)",
            (
                manifest.manifest_id,
                manifest.schema_revision,
                manifest.manifest_version,
                manifest.push_id,
            ),
        )
    cache.upsert_documents(manifest.manifest_id, [{"data": {"id": "one", "value": 1}}])
    cache.apply_events(manifest.manifest_id, [], [], 10, manifest.schema_revision)
    cache.mark_synced(
        manifest.manifest_id, schema_revision=manifest.schema_revision, synced_at=20, record_count=1
    )


def test_publish_is_atomic_and_preserves_other_stream(tmp_path):
    live, stage = HealthCache(tmp_path / "live.db"), HealthCache(tmp_path / "stage.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    other = ManifestInfo("com.samsung.health.other", 1, 1)
    seed(live, other)
    seed(stage, manifest)
    with pytest.raises(SamsungHealthCloudError):
        live.publish_stream(stage.path, ManifestInfo(manifest.manifest_id, 3, 1))
    assert live.load() == [other]
    live.publish_stream(stage.path, manifest)
    assert live.load() == [manifest, other]
    assert live.checkpoint(manifest.manifest_id) == 10
    assert live.total_records(manifest.manifest_id) == 1
    assert live.publish_stream(stage.path, manifest) == "already_active"
    assert live.total_records(other.manifest_id) == 1


def test_publish_rolls_back_on_insert_failure(tmp_path):
    live, stage = HealthCache(tmp_path / "live.db"), HealthCache(tmp_path / "stage.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    seed(stage, manifest)
    with live._connect() as db:
        db.execute(
            "CREATE TRIGGER reject_state BEFORE INSERT ON sync_state BEGIN SELECT RAISE(ABORT, 'test'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        live.publish_stream(stage.path, manifest)
    assert live.total_records(manifest.manifest_id) == 0
    assert live.checkpoint(manifest.manifest_id) is None
    with live._connect() as db:
        db.execute("DROP TRIGGER reject_state")
    live.publish_stream(stage.path, manifest)
    assert live.total_records(manifest.manifest_id) == 1


def test_publication_waits_for_compound_reader(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    live, stage = HealthCache(tmp_path / "live.db"), HealthCache(tmp_path / "stage.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    seed(stage, manifest)
    started = Event()

    def publish():
        started.set()
        return live.publish_stream(stage.path, manifest)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with live.publication_lock():
            future = executor.submit(publish)
            assert started.wait(2)
            assert not future.done()
            assert live.total_records(manifest.manifest_id) == 0
        assert future.result(timeout=5) == "published"
    assert live.total_records(manifest.manifest_id) == 1

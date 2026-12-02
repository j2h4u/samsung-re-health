import pathlib
import sqlite3
from contextlib import closing

import pytest

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.exceptions import SamsungHealthCloudError
from samsung_health_cloud.models import ManifestInfo


def seed(cache: HealthCache, manifest: ManifestInfo) -> None:
    with closing(cache._connect()) as db, db:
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


def test_publish_is_atomic_and_preserves_other_stream(tmp_path: pathlib.Path):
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


def test_publish_rolls_back_on_insert_failure(tmp_path: pathlib.Path):
    live, stage = HealthCache(tmp_path / "live.db"), HealthCache(tmp_path / "stage.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    seed(stage, manifest)
    with closing(live._connect()) as db, db:
        db.execute(
            "CREATE TRIGGER reject_state BEFORE INSERT ON sync_state BEGIN SELECT RAISE(ABORT, 'test'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        live.publish_stream(stage.path, manifest)
    assert live.total_records(manifest.manifest_id) == 0
    assert live.checkpoint(manifest.manifest_id) is None
    with closing(live._connect()) as db, db:
        db.execute("DROP TRIGGER reject_state")
    live.publish_stream(stage.path, manifest)
    assert live.total_records(manifest.manifest_id) == 1


def test_publication_waits_for_compound_reader(tmp_path: pathlib.Path):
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


def test_active_catalog_export_is_offline_and_create_only(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
):
    import json

    from samsung_health_cloud.cli import main

    live = HealthCache(tmp_path / "live.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    seed(live, manifest)
    output = tmp_path / "active.json"
    assert main(["--cache", str(live.path), "manifests", "export", str(output)]) == 0
    assert json.loads(output.read_text())["manifests"][0]["manifest_id"] == manifest.manifest_id
    assert output.stat().st_mode & 0o777 == 0o600
    assert main(["--cache", str(live.path), "manifests", "export", str(output)]) != 0
    assert json.loads(output.read_text())["manifests"][0]["manifest_id"] == manifest.manifest_id
    capsys.readouterr()


def test_process_crash_rolls_back_publication(tmp_path: pathlib.Path):
    import multiprocessing
    import os
    import signal

    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("requires fork to interrupt the writer")
    live, stage = HealthCache(tmp_path / "live.db"), HealthCache(tmp_path / "stage.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    seed(stage, manifest)
    with closing(live._connect()) as db, db:
        db.execute(
            "CREATE TRIGGER pause_state BEFORE INSERT ON sync_state BEGIN SELECT pause_test(); END"
        )
    ctx = multiprocessing.get_context("fork")
    paused = ctx.Event()

    def writer():
        original = live._connect

        def connect():
            db = original()

            def pause():
                paused.set()
                signal.pause()

            db.create_function("pause_test", 0, pause)
            return db

        live._connect = connect
        live.publish_stream(stage.path, manifest)

    process = ctx.Process(target=writer)
    process.start()
    try:
        assert paused.wait(5)
        assert process.pid is not None
        os.kill(process.pid, signal.SIGKILL)
        process.join(5)
        assert not process.is_alive()
        assert live.total_records(manifest.manifest_id) == 0
        assert live.checkpoint(manifest.manifest_id) is None
        with closing(live._connect()) as db, db:
            db.execute("DROP TRIGGER pause_state")
        assert live.publish_stream(stage.path, manifest) == "published"
    finally:
        if process.is_alive():
            process.kill()
            process.join()


def test_publish_rejects_malformed_staged_document(tmp_path: pathlib.Path):
    live, stage = HealthCache(tmp_path / "live.db"), HealthCache(tmp_path / "stage.db")
    manifest = ManifestInfo("com.samsung.health.example", 2, 1)
    seed(stage, manifest)
    with closing(stage._connect()) as db, db:
        db.execute(
            "UPDATE documents SET envelope_json = '{}' WHERE manifest_id = ?",
            (manifest.manifest_id,),
        )
    with pytest.raises(SamsungHealthCloudError, match="incomplete or mismatched"):
        live.publish_stream(stage.path, manifest)
    assert not live.catalog_exists()
    assert live.total_records(manifest.manifest_id) == 0

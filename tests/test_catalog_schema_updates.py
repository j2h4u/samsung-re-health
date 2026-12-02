"""Published revisions remain unchanged and reuse matching sync checkpoints."""

import pathlib
from contextlib import closing

import httpx

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.data import CloudDataClient
from samsung_health_cloud.sync import CacheSynchronizer


def test_published_revision_reuses_checkpoint(tmp_path: pathlib.Path):
    manifest = ManifestInfo("com.samsung.health.exercise", 17, 1)
    cache = HealthCache(tmp_path / "cache.sqlite3")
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
    cache.apply_events(manifest.manifest_id, [], [], 123, 17)
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        return httpx.Response(
            200, json={"updated": [], "deleted": [], "checkPoint": 124, "hasNext": False}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        syncer = CacheSynchronizer(cache, CloudDataClient(http), cloud_authorization="synthetic")
        result = syncer.sync(cache.load())
    assert result["failed_manifests"] == 0
    assert requests and all(request.url.path.endswith("/events") for request in requests)
    assert cache.load() == [manifest]

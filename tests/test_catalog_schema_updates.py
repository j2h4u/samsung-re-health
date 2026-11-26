"""Published revisions remain unchanged and reuse matching sync checkpoints."""

import httpx

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog import CatalogStore, ManifestInfo
from samsung_health_cloud.data import CloudDataClient
from samsung_health_cloud.sync import CacheSynchronizer


def test_published_revision_reuses_checkpoint(tmp_path):
    store = CatalogStore(tmp_path / "catalog.json")
    manifest = ManifestInfo("com.samsung.health.exercise", 17, 1)
    store.save([manifest])
    cache = HealthCache(tmp_path / "cache.sqlite3")
    cache.apply_events(manifest.manifest_id, [], [], 123, 17)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"updated": [], "deleted": [], "checkPoint": 124, "hasNext": False})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        syncer = CacheSynchronizer(cache, CloudDataClient(http), cloud_authorization="synthetic")
        result = syncer.sync(store.load())
    assert result["failed_manifests"] == 0
    assert requests and all(request.url.path.endswith("/events") for request in requests)
    assert store.load() == [manifest]

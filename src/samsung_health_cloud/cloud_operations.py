from __future__ import annotations

import httpx

from .auth import HealthAuth
from .cache import HealthCache
from .config import HealthConfig
from .data import CloudDataClient
from .exceptions import SamsungHealthCloudError, UsageError
from .scsp import ScspIdentity
from .service import SamsungHealthService
from .state import StateStore
from .sync import CacheSynchronizer
from .universal import resolve_manifest


SDK_CORE_IDS = frozenset({
    "com.samsung.health.sleep", "com.samsung.health.sleep_stage",
    "com.samsung.health.heart_rate", "com.samsung.health.oxygen_saturation",
    "com.samsung.shealth.step_daily_trend", "com.samsung.health.exercise",
    "com.samsung.health.weight",
})


def sync_manifests(cache, data_client, cloud_authorization, manifests, *, force=False,
                   max_age_ms=0, run_id=None):
    return CacheSynchronizer(cache, data_client, cloud_authorization=cloud_authorization).sync(
        manifests, force=force, max_age_ms=max_age_ms, run_id=run_id
    )


def synchronize(config: HealthConfig, *, all_types: bool, max_download_mib: int | None,
                force: bool = False, run_id: str | None = None) -> dict:
    """Run a complete cloud sync using explicit configuration and operation options."""
    if max_download_mib is not None and max_download_mib < 1:
        raise UsageError("--max-download-mib must be positive")
    cache = HealthCache(config.cache_path)
    with cache.sync_lock(), httpx.Client(timeout=config.timeout, follow_redirects=False) as http:
        service = SamsungHealthService(
            store=StateStore(config.state_path), master_state_path=config.master_state_path,
            health_auth=HealthAuth(http), scsp=ScspIdentity(http, profile=config.device_profile),
        )
        state = service.initialize()
        manifests = cache.load()
        if not manifests:
            raise SamsungHealthCloudError("local Samsung Health manifest catalog is missing")
        if not all_types:
            from .analytics import HEART_RATE, SLEEP, STEP_DAILY, WEIGHT
            core = {HEART_RATE, SLEEP, STEP_DAILY, WEIGHT}
            manifests = [m for m in manifests if m.manifest_id in core] or manifests
        data = CloudDataClient(
            http, profile=config.device_profile,
            download_budget_bytes=max_download_mib * 1024**2 if max_download_mib is not None else None,
        )
        result = sync_manifests(cache, data, state.cloud_token, manifests, force=force, run_id=run_id)
        result["downloaded_bytes"] = data.downloaded_bytes
        return result

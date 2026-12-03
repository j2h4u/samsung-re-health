from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

import httpx

from .account_operations import master_state_for_consumption
from .analytics import HEART_RATE, SLEEP, STEP_DAILY, WEIGHT
from .auth import HealthAuth
from .cache import HealthCache
from .catalog import ManifestInfo
from .config import HealthConfig
from .data import CloudDataClient
from .exceptions import SamsungHealthCloudError, UsageError
from .exporter import JsonlExporter
from .filters import filter_records
from .scsp import ScspIdentity
from .service import SamsungHealthService
from .state import HealthState, StateStore
from .sync import CacheSynchronizer, SyncError, SyncResult
from .universal import resolve_manifest

if TYPE_CHECKING:
    from .models import DeviceProfile

CORE_MANIFEST_IDS = (STEP_DAILY, SLEEP, HEART_RATE, WEIGHT)

SDK_CORE_IDS = frozenset(
    {
        "com.samsung.health.sleep",
        "com.samsung.health.sleep_stage",
        "com.samsung.health.heart_rate",
        "com.samsung.health.oxygen_saturation",
        "com.samsung.shealth.step_daily_trend",
        "com.samsung.health.exercise",
        "com.samsung.health.weight",
    }
)


class ExportSummary(TypedDict):
    exported_manifests: int
    failed_manifests: int
    total_records: int
    errors: list[SyncError]
    error_count: NotRequired[int]


@contextmanager
# Session setup needs both storage paths and explicit operation options.
def online_session(  # noqa: PLR0913
    store: StateStore,
    master_state_path: Path,
    profile: DeviceProfile,
    cache_path: Path,
    max_download_mib: int | None,
    *,
    data: bool,
    catalog: bool,
) -> Iterator[
    tuple[HealthState, CloudDataClient | None, HealthCache | None, list[ManifestInfo] | None]
]:
    """Initialize cloud access and keep its HTTP client alive for the operation."""
    with httpx.Client(timeout=90.0, follow_redirects=False) as http:
        state = cloud_service(
            http, store, master_state_for_consumption(master_state_path), profile
        ).initialize()
        data_client = cloud_data_client(http, profile, max_download_mib) if data else None
        manifests = None
        cache = None
        if catalog:
            cache = HealthCache(cache_path)
            manifests = cache.load()
            if not manifests:
                raise SamsungHealthCloudError("local Samsung Health manifest catalog is missing")
        yield state, data_client, cache, manifests


# Sync forwards selection and run options to the synchronizer.
def sync_manifests(  # noqa: PLR0913
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    *,
    force: bool = False,
    max_age_ms: int = 15 * 60 * 1000,
    run_id: str | None = None,
) -> SyncResult:
    return CacheSynchronizer(cache, data_client, cloud_authorization=cloud_authorization).sync(
        manifests, force=force, max_age_ms=max_age_ms, run_id=run_id
    )


def synchronize(
    config: HealthConfig,
    *,
    all_types: bool,
    max_download_mib: int | None,
    force: bool = False,
    run_id: str | None = None,
) -> SyncResult:
    """Run a complete cloud sync using explicit configuration and operation options."""
    if max_download_mib is not None and max_download_mib < 1:
        raise UsageError("--max-download-mib must be positive")
    cache = HealthCache(config.cache_path)
    with cache.sync_lock(), httpx.Client(timeout=config.timeout, follow_redirects=False) as http:
        service = cloud_service(
            http, StateStore(config.state_path), config.master_state_path, config.device_profile
        )
        state = service.initialize()
        manifests = cache.load()
        if not manifests:
            raise SamsungHealthCloudError("local Samsung Health manifest catalog is missing")
        data = cloud_data_client(http, config.device_profile, max_download_mib)
        return sync_selected(
            cache,
            data,
            state.cloud_token,
            manifests,
            all_types=all_types,
            force=force,
            run_id=run_id,
        )


def selected_manifests(
    manifests: list[ManifestInfo], all_types: bool = False
) -> list[ManifestInfo]:
    if all_types:
        return manifests
    return [m for m in manifests if m.manifest_id in CORE_MANIFEST_IDS] or manifests


# Export forwards credentials, pagination, time bounds, and failure policy.
def export_all(  # noqa: PLR0913
    *,
    data_client: CloudDataClient,
    exporter: JsonlExporter,
    manifests: list[ManifestInfo],
    cloud_authorization: str,
    output_dir: Path,
    page_size: int,
    e2ee_state: str,
    stop_on_error: bool,
    since_ms: int | None,
    until_ms: int | None,
) -> ExportSummary:
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    summary: ExportSummary = {
        "exported_manifests": 0,
        "failed_manifests": 0,
        "total_records": 0,
        "errors": [],
    }
    for manifest in manifests:
        out_file = output_dir / f"{manifest.manifest_id}.jsonl"
        try:
            res = exporter.export_manifest(
                data_client=data_client,
                manifest=manifest,
                cloud_authorization=cloud_authorization,
                output_path=out_file,
                page_size=page_size,
                e2ee_state=e2ee_state,
                since_ms=since_ms,
                until_ms=until_ms,
            )
            summary["exported_manifests"] += 1
            summary["total_records"] += res.record_count
        except Exception as exc:  # noqa: BLE001  # Isolate each manifest export failure.
            summary["failed_manifests"] += 1
            summary["errors"].append({"manifest_id": manifest.manifest_id, "error": str(exc)})
            if stop_on_error:
                break
    summary["error_count"] = len(summary["errors"])
    return summary


def analysis_manifests(query: str, manifests: list[ManifestInfo]) -> list[ManifestInfo]:
    normalized = query.lower().replace("-", "_")
    if normalized in {"sleep", "night", "sleep_analysis"}:
        ids = {
            "com.samsung.health.sleep",
            "com.samsung.health.sleep_stage",
            "com.samsung.health.heart_rate",
            "com.samsung.health.oxygen_saturation",
            "com.samsung.shealth.sleep_snoring",
        }
    elif normalized in {"activity", "distance", "steps", "step_daily_trend"}:
        ids = {"com.samsung.shealth.step_daily_trend"}
    elif normalized in {"exercise", "workout"}:
        ids = {"com.samsung.health.exercise"}
    else:
        ids = {resolve_manifest(manifests, query).manifest_id}
    return [item for item in manifests if item.manifest_id in ids]


# SDK callers supply their established sync options separately.
def sdk_sync(  # noqa: PLR0913, PLR0917
    service: SamsungHealthService,
    cache: HealthCache,
    http_client: httpx.Client,
    config: HealthConfig,
    manifest_id: str | None,
    all_types: bool,
    force: bool,
) -> SyncResult:
    if manifest_id and all_types:
        raise UsageError("cannot combine specific manifest_id with all_types=True")
    state = service.initialize()
    manifests = cache.load()
    if not manifests:
        raise SamsungHealthCloudError("manifest catalog is empty; unable to sync")
    if manifest_id:
        targets = [resolve_manifest(manifests, manifest_id)]
    elif all_types:
        targets = manifests
    else:
        targets = [m for m in manifests if m.manifest_id in SDK_CORE_IDS] or manifests
    data_client = CloudDataClient(http_client, profile=config.device_profile)
    return sync_manifests(cache, data_client, state.cloud_token, targets, force=force, max_age_ms=0)


# Document queries forward pagination, encryption, time bounds, and limit.
def read_documents(  # noqa: PLR0913
    data_client: CloudDataClient,
    manifest: ManifestInfo,
    cloud_authorization: str,
    *,
    page_size: int,
    e2ee_state: str,
    since_ms: int | None,
    until_ms: int | None,
    limit: int | None,
) -> list[dict[str, object]]:
    records = data_client.iter_documents(
        manifest_id=manifest.manifest_id,
        schema_revision=manifest.schema_revision,
        cloud_authorization=cloud_authorization,
        page_size=page_size,
        e2ee_state=e2ee_state,
        start_time=since_ms,
        end_time=until_ms,
    )
    return list(islice(filter_records(records, since_ms=since_ms, until_ms=until_ms), limit))


def cloud_data_client(
    http_client: httpx.Client, profile: DeviceProfile, max_download_mib: int | None
) -> CloudDataClient:
    if max_download_mib is not None and max_download_mib < 1:
        raise UsageError("--max-download-mib must be positive")
    return CloudDataClient(
        http_client,
        profile=profile,
        download_budget_bytes=max_download_mib * 1024**2 if max_download_mib is not None else None,
    )


def cloud_service(
    http_client: httpx.Client, store: StateStore, master_state_path: Path, profile: DeviceProfile
) -> SamsungHealthService:
    return SamsungHealthService(
        store=store,
        master_state_path=master_state_path,
        health_auth=HealthAuth(http_client),
        scsp=ScspIdentity(http_client, profile=profile),
    )


def refresh_analysis(
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    query: str,
) -> None:
    sync_manifests(cache, data_client, cloud_authorization, analysis_manifests(query, manifests))


def refresh_data(
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    query: str,
) -> ManifestInfo:
    manifest = resolve_manifest(manifests, query)
    sync_manifests(cache, data_client, cloud_authorization, [manifest])
    return manifest


def refresh_report(
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    report: str,
) -> None:
    report_ids: dict[str, tuple[str, ...]] = {
        "steps": (STEP_DAILY,),
        "sleep": (SLEEP,),
        "heart-rate": (HEART_RATE,),
        "weight": (WEIGHT,),
        "summary": CORE_MANIFEST_IDS,
    }
    selected_ids = report_ids[report]
    selected = [m for m in selected_manifests(manifests) if m.manifest_id in selected_ids]
    sync_manifests(cache, data_client, cloud_authorization, selected)


# Sync selection preserves the caller options and run identifier.
def sync_selected(  # noqa: PLR0913
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    *,
    all_types: bool,
    force: bool,
    run_id: str | None,
) -> SyncResult:
    selected = selected_manifests(manifests, all_types=all_types)
    result = sync_manifests(
        cache, data_client, cloud_authorization, selected, force=force, max_age_ms=0, run_id=run_id
    )
    result["downloaded_bytes"] = data_client.downloaded_bytes
    return result

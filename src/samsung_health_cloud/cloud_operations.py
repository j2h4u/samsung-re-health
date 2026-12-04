from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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
from .exceptions import DownloadBudgetExceeded, SamsungHealthCloudError, UsageError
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

_SAFE_EXPORT_ERRORS = frozenset(
    {
        "export page is missing its documents list",
        "export checkpoint page index is inconsistent",
        "export page is missing its continuation flag",
        "export page is missing its next page token",
        "export page directory must not be a symlink",
        "export stopped before the final page",
        "export output must not be a symlink",
        "invalid export checkpoint",
        "export checkpoint does not match the requested export",
        "export checkpoint must not be a symlink",
        "unable to read export checkpoint",
        "export file must not be a symlink",
        "unexpected export page found",
        "export checkpoint is missing a page",
        "pending export page integrity check failed",
        "export page must not be a symlink",
        "export page integrity check failed",
        "unable to verify export integrity",
    }
)


class ExportSummary(TypedDict):
    exported_manifests: int
    failed_manifests: int
    total_records: int
    errors: list[SyncError]
    error_count: NotRequired[int]


@dataclass(frozen=True, slots=True)
class SyncSelection:
    manifest_id: str | None
    all_types: bool
    force: bool


@dataclass(frozen=True, slots=True)
class SyncRun:
    all_types: bool
    force: bool
    run_id: str | None


@dataclass(frozen=True, slots=True)
class SyncOptions:
    force: bool = False
    max_age_ms: int = 15 * 60 * 1000
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class SessionOptions:
    cache_path: Path
    max_download_mib: int | None
    data: bool
    catalog: bool


@dataclass(frozen=True, slots=True)
class DocumentOptions:
    page_size: int
    e2ee_state: str
    since_ms: int | None
    until_ms: int | None


@dataclass(frozen=True, slots=True)
class ExportOptions:
    output_dir: Path
    documents: DocumentOptions
    stop_on_error: bool


@contextmanager
def online_session(
    store: StateStore,
    master_state_path: Path,
    profile: DeviceProfile,
    options: SessionOptions,
) -> Iterator[
    tuple[HealthState, CloudDataClient | None, HealthCache | None, list[ManifestInfo] | None]
]:
    """Initialize cloud access and keep its HTTP client alive for the operation."""
    with httpx.Client(timeout=90.0, follow_redirects=False) as http:
        state = cloud_service(
            http, store, master_state_for_consumption(master_state_path), profile
        ).initialize()
        data_client = (
            cloud_data_client(http, profile, options.max_download_mib) if options.data else None
        )
        manifests = None
        cache = None
        if options.catalog:
            cache = HealthCache(options.cache_path)
            manifests = cache.load()
            if not manifests:
                raise SamsungHealthCloudError("local Samsung Health manifest catalog is missing")
        yield state, data_client, cache, manifests


def sync_manifests(
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    *,
    options: SyncOptions | None = None,
) -> SyncResult:
    options = options or SyncOptions()
    return CacheSynchronizer(cache, data_client, cloud_authorization=cloud_authorization).sync(
        manifests, force=options.force, max_age_ms=options.max_age_ms, run_id=options.run_id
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
            run=SyncRun(all_types, force, run_id),
        )


def selected_manifests(
    manifests: list[ManifestInfo], all_types: bool = False
) -> list[ManifestInfo]:
    if all_types:
        return manifests
    return [m for m in manifests if m.manifest_id in CORE_MANIFEST_IDS] or manifests


def export_all(
    *,
    data_client: CloudDataClient,
    exporter: JsonlExporter,
    manifests: list[ManifestInfo],
    cloud_authorization: str,
    options: ExportOptions,
) -> ExportSummary:
    options.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    summary: ExportSummary = {
        "exported_manifests": 0,
        "failed_manifests": 0,
        "total_records": 0,
        "errors": [],
    }
    for manifest in manifests:
        out_file = options.output_dir / f"{manifest.manifest_id}.jsonl"
        try:
            res = exporter.export_manifest(
                data_client=data_client,
                manifest=manifest,
                cloud_authorization=cloud_authorization,
                output_path=out_file,
                page_size=options.documents.page_size,
                e2ee_state=options.documents.e2ee_state,
                since_ms=options.documents.since_ms,
                until_ms=options.documents.until_ms,
            )
            summary["exported_manifests"] += 1
            summary["total_records"] += res.record_count
        except Exception as exc:  # noqa: BLE001 - Isolate each manifest export failure.
            summary["failed_manifests"] += 1
            if isinstance(exc, DownloadBudgetExceeded):
                message = "download budget exhausted"
            elif isinstance(exc, SamsungHealthCloudError) and str(exc) in _SAFE_EXPORT_ERRORS:
                message = str(exc)
            else:
                message = f"{type(exc).__name__}: export failed"
            summary["errors"].append({"manifest_id": manifest.manifest_id, "error": message})
            if options.stop_on_error:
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


def sdk_sync(
    service: SamsungHealthService,
    cache: HealthCache,
    http_client: httpx.Client,
    config: HealthConfig,
    selection: SyncSelection,
) -> SyncResult:
    if selection.manifest_id and selection.all_types:
        raise UsageError("cannot combine specific manifest_id with all_types=True")
    state = service.initialize()
    manifests = cache.load()
    if not manifests:
        raise SamsungHealthCloudError("manifest catalog is empty; unable to sync")
    if selection.manifest_id:
        targets = [resolve_manifest(manifests, selection.manifest_id)]
    elif selection.all_types:
        targets = manifests
    else:
        targets = [m for m in manifests if m.manifest_id in SDK_CORE_IDS] or manifests
    data_client = CloudDataClient(http_client, profile=config.device_profile)
    return sync_manifests(
        cache, data_client, state.cloud_token, targets, options=SyncOptions(selection.force, 0)
    )


def read_documents(
    data_client: CloudDataClient,
    manifest: ManifestInfo,
    cloud_authorization: str,
    *,
    options: DocumentOptions,
    limit: int | None,
) -> list[dict[str, object]]:
    records = data_client.iter_documents(
        manifest_id=manifest.manifest_id,
        schema_revision=manifest.schema_revision,
        cloud_authorization=cloud_authorization,
        page_size=options.page_size,
        e2ee_state=options.e2ee_state,
        start_time=options.since_ms,
        end_time=options.until_ms,
    )
    return list(
        islice(filter_records(records, since_ms=options.since_ms, until_ms=options.until_ms), limit)
    )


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


def sync_selected(
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    *,
    run: SyncRun,
) -> SyncResult:
    selected = selected_manifests(manifests, all_types=run.all_types)
    result = sync_manifests(
        cache,
        data_client,
        cloud_authorization,
        selected,
        options=SyncOptions(run.force, 0, run.run_id),
    )
    result["downloaded_bytes"] = data_client.downloaded_bytes
    return result

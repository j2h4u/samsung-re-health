from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from http import HTTPStatus
from typing import NotRequired, TypedDict, cast

from . import ops_journal
from .auth import SamsungHealthCloudError
from .cache import HealthCache
from .catalog import ManifestInfo
from .exceptions import (
    DocumentRequestError,
    DownloadBudgetExceeded,
    DuplicateSnapshotCursor,
    NetworkError,
    SavedSnapshotCursorRejected,
)
from .file_lock import SidecarLock
from .sync_pages import EventPage as EventPage
from .sync_pages import InvalidSyncPage as InvalidSyncPage
from .sync_pages import PageClient, event_pages, snapshot_pages
from .sync_pages import SnapshotPage as SnapshotPage

_HTTP_SERVER_ERROR_END = 600
_CONSECUTIVE_CONNECTION_FAILURE_LIMIT = 3


class SyncError(TypedDict):
    manifest_id: str
    error: str


class SyncResult(TypedDict):
    synced_manifests: int
    bootstrapped_manifests: int
    event_pages: int
    skipped_fresh: int
    failed_manifests: int
    unavailable_manifests: int
    fetched_records: int
    written_records: int
    pruned_records: int
    errors: list[SyncError]
    downloaded_bytes: NotRequired[int]
    failure_reason: NotRequired[str]


class _ManifestField(TypedDict, total=False):
    manifest_id: str


def _manifest_field(manifest_id: str) -> _ManifestField:
    if re.fullmatch(r"com\.samsung\.(?:health|shealth)(?:\.[a-z0-9_]+)+", manifest_id):
        return {"manifest_id": manifest_id}
    return {}


def _unavailable(exc: SamsungHealthCloudError) -> bool:
    return not isinstance(exc, SavedSnapshotCursorRejected) and "HTTP 404" in str(exc)


def _sync_error_message(exc: SamsungHealthCloudError) -> str:
    if isinstance(exc, DownloadBudgetExceeded):
        return "download budget exhausted"
    if isinstance(exc, SavedSnapshotCursorRejected):
        return "saved snapshot cursor rejected"
    if isinstance(exc, DuplicateSnapshotCursor):
        return "snapshot cursor repeated"
    if isinstance(exc, InvalidSyncPage):
        return "invalid cloud sync page"
    return "SamsungHealthCloudError: sync failed"


def _record_failure_reason(result: SyncResult, reason: str) -> None:
    if result.get("failure_reason", reason) != reason:
        reason = "sync_failed"
    result["failure_reason"] = reason


def _emit_budget_exhausted(exc: SamsungHealthCloudError, run_id: str, manifest_id: str) -> None:
    if isinstance(exc, DownloadBudgetExceeded):
        ops_journal.emit(
            "sync",
            "budget_exhausted",
            run_id=run_id,
            outcome="error",
            **_manifest_field(manifest_id),
        )


class CacheSynchronizer:
    def __init__(
        self,
        cache: HealthCache,
        data_client: PageClient,
        *,
        cloud_authorization: str,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self.cache = cache
        self.data_client = data_client
        self.cloud_authorization = cloud_authorization
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))

    def sync(
        self,
        manifests: Iterable[ManifestInfo],
        *,
        max_age_ms: int = 0,
        force: bool = False,
        run_id: str | None = None,
    ) -> SyncResult:
        own_run = run_id is None
        run_id = run_id or ops_journal.new_run_id()
        started = time.monotonic()
        if own_run:
            ops_journal.emit("sync", "started", run_id=run_id)
        outcome = "error"
        result = None
        try:
            with SidecarLock(self.cache.path.with_name(self.cache.path.name + ".sync.lock")):
                result = self._sync(manifests, max_age_ms=max_age_ms, force=force, run_id=run_id)
            outcome = "partial" if result["failed_manifests"] else "ok"
            return result
        except (KeyboardInterrupt, SystemExit):
            outcome = "cancelled"
            raise
        finally:
            if own_run:
                ops_journal.emit(
                    "sync",
                    "finished",
                    run_id=run_id,
                    outcome=outcome,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    **(
                        {
                            "streams_ok": result["synced_manifests"],
                            "streams_failed": result["failed_manifests"],
                            "documents_received": result["fetched_records"],
                            "documents_written": result["written_records"],
                            "bytes_downloaded": cast(
                                int, getattr(self.data_client, "downloaded_bytes", 0)
                            ),
                        }
                        if result is not None
                        else {}
                    ),
                )

    def _bootstrap(self, manifest: ManifestInfo, result: SyncResult) -> int:
        progress = self.cache.snapshot_progress(manifest.manifest_id, manifest.schema_revision)
        snapshot_started: int | None = None
        for snapshot in snapshot_pages(
            self.data_client, manifest, self.cloud_authorization, progress
        ):
            result["written_records"] += self.cache.snapshot_page(
                manifest.manifest_id,
                manifest.schema_revision,
                snapshot.documents,
                snapshot.started,
                snapshot.next_token,
            )
            result["fetched_records"] += len(snapshot.documents)
            snapshot_started = snapshot.started
        if snapshot_started is None:
            raise RuntimeError("snapshot yielded no pages")
        return snapshot_started

    def _pull_changes(self, manifest: ManifestInfo, checkpoint: int, result: SyncResult) -> None:
        for events in event_pages(self.data_client, manifest, self.cloud_authorization, checkpoint):
            written, pruned = self.cache.apply_events(
                manifest.manifest_id,
                events.documents,
                events.deleted_ids,
                events.checkpoint,
                manifest.schema_revision,
            )
            result["written_records"] += written
            result["pruned_records"] += pruned
            result["fetched_records"] += len(events.documents)
            result["event_pages"] += 1

    def _sync_stream(self, manifest: ManifestInfo, result: SyncResult) -> None:
        checkpoint = self.cache.checkpoint(manifest.manifest_id, manifest.schema_revision)
        if checkpoint is None:
            checkpoint = self._bootstrap(manifest, result)
            result["bootstrapped_manifests"] += 1
        self._pull_changes(manifest, checkpoint, result)
        self.cache.mark_synced(
            manifest.manifest_id,
            schema_revision=manifest.schema_revision,
            synced_at=self.now_ms(),
            record_count=self.cache.total_records(manifest.manifest_id),
        )
        result["synced_manifests"] += 1

    def _record_failure(
        self, manifest: ManifestInfo, result: SyncResult, now: int, message: str
    ) -> None:
        self.cache.mark_synced(
            manifest.manifest_id,
            schema_revision=manifest.schema_revision,
            synced_at=now,
            record_count=self.cache.total_records(manifest.manifest_id),
            error=message,
        )
        result["failed_manifests"] += 1
        result["errors"].append({"manifest_id": manifest.manifest_id, "error": message})

    def _record_unavailable(self, manifest: ManifestInfo, result: SyncResult, now: int) -> None:
        self.cache.mark_synced(
            manifest.manifest_id,
            schema_revision=manifest.schema_revision,
            synced_at=now,
            record_count=self.cache.total_records(manifest.manifest_id),
            error="unavailable: HTTP 404",
        )
        result["unavailable_manifests"] += 1

    def _record_cloud_failure(
        self,
        exc: SamsungHealthCloudError,
        manifest: ManifestInfo,
        result: SyncResult,
        now: int,
        connection_failures: int,
    ) -> tuple[int, bool]:
        reason = (
            "cloud_unreachable"
            if isinstance(exc, NetworkError)
            or (
                isinstance(exc, DocumentRequestError)
                and HTTPStatus.INTERNAL_SERVER_ERROR <= exc.status_code < _HTTP_SERVER_ERROR_END
            )
            else "sync_failed"
        )
        connection_failures = connection_failures + 1 if reason == "cloud_unreachable" else 0
        _record_failure_reason(result, reason)
        self._record_failure(manifest, result, now, _sync_error_message(exc))
        if isinstance(exc, DownloadBudgetExceeded):
            return connection_failures, True
        if connection_failures >= _CONSECUTIVE_CONNECTION_FAILURE_LIMIT:
            result["failure_reason"] = "cloud_unreachable"
            return connection_failures, True
        return connection_failures, False

    def _is_fresh(
        self, manifest: ManifestInfo, status: dict[str, object], now: int, max_age_ms: int
    ) -> bool:
        return (
            status["unfinished"] == 0
            and self.cache.checkpoint(manifest.manifest_id, manifest.schema_revision) is not None
            and status["schema_revision"] == manifest.schema_revision
            and status["error"] is None
            and now - cast(int, status["last_sync_ms"]) <= max_age_ms
        )

    def _sync(
        self,
        manifests: Iterable[ManifestInfo],
        *,
        max_age_ms: int = 0,
        force: bool = False,
        run_id: str,
    ) -> SyncResult:
        result: SyncResult = {
            "synced_manifests": 0,
            "bootstrapped_manifests": 0,
            "event_pages": 0,
            "skipped_fresh": 0,
            "failed_manifests": 0,
            "unavailable_manifests": 0,
            "fetched_records": 0,
            "written_records": 0,
            "pruned_records": 0,
            "errors": [],
        }
        now = self.now_ms()
        connection_failures = 0
        for manifest in manifests:
            safe_manifest = _manifest_field(manifest.manifest_id)
            stream_started = time.monotonic()
            stream_outcome = "error"
            counts_before = {
                "fetched_records": result["fetched_records"],
                "written_records": result["written_records"],
            }
            bytes_before = cast(int, getattr(self.data_client, "downloaded_bytes", 0))
            ops_journal.emit("sync", "stream_started", run_id=run_id, **safe_manifest)
            try:
                status = self.cache.sync_status(manifest.manifest_id)
                if not force and status and self._is_fresh(manifest, status, now, max_age_ms):
                    result["skipped_fresh"] += 1
                    stream_outcome = "skipped"
                    continue
                try:
                    self.cache.begin_sync(manifest.manifest_id, manifest.schema_revision)
                    self._sync_stream(manifest, result)
                    stream_outcome = "ok"
                    connection_failures = 0
                except SamsungHealthCloudError as exc:
                    if _unavailable(exc):
                        connection_failures = 0
                        self._record_unavailable(manifest, result, now)
                        stream_outcome = "skipped"
                        continue
                    connection_failures, stop = self._record_cloud_failure(
                        exc, manifest, result, now, connection_failures
                    )
                    _emit_budget_exhausted(exc, run_id, manifest.manifest_id)
                    if stop:
                        break
                except Exception as exc:  # noqa: BLE001 - Isolate failures and omit request details.
                    connection_failures = 0
                    result["failure_reason"] = "sync_failed"
                    message = f"{type(exc).__name__}: sync failed"
                    self._record_failure(manifest, result, now, message)
            except (KeyboardInterrupt, SystemExit):
                stream_outcome = "cancelled"
                raise
            finally:
                ops_journal.emit(
                    "sync",
                    "stream_finished",
                    run_id=run_id,
                    outcome=stream_outcome,
                    duration_ms=int((time.monotonic() - stream_started) * 1000),
                    bytes_downloaded=cast(int, getattr(self.data_client, "downloaded_bytes", 0))
                    - bytes_before,
                    documents_received=result["fetched_records"] - counts_before["fetched_records"],
                    documents_written=result["written_records"] - counts_before["written_records"],
                    **safe_manifest,
                )
        return result

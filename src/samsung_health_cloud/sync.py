from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .auth import SamsungHealthCloudError
from .cache import HealthCache
from .catalog import ManifestInfo
from .exceptions import DownloadBudgetExceeded
from .file_lock import SidecarLock


class InvalidSyncPage(SamsungHealthCloudError):
    """A cloud response cannot safely advance the sync checkpoint."""


@dataclass(frozen=True)
class SnapshotPage:
    documents: list[dict]
    started: int
    next_token: str | None

    @classmethod
    def parse(cls, page: dict, started: int | None, seen_tokens: set[str]) -> SnapshotPage:
        documents = page.get("documents")
        timestamp = page.get("pagingStartedAt")
        has_next = page.get("hasNext")
        if (
            not isinstance(documents, list)
            or any(
                not isinstance(doc, dict) or not isinstance(doc.get("data"), dict)
                for doc in documents
            )
            or type(timestamp) is not int
            or timestamp < 0
            or type(has_next) is not bool
            or (started is not None and started != timestamp)
        ):
            raise InvalidSyncPage("invalid snapshot page")
        token = page.get("nextPageToken") if has_next else None
        if has_next and (not isinstance(token, str) or not token or token in seen_tokens):
            raise InvalidSyncPage("invalid snapshot pagination")
        return cls(documents, timestamp, token)


@dataclass(frozen=True)
class EventPage:
    documents: list[dict]
    deleted_ids: list[str]
    checkpoint: int
    has_next: bool

    @classmethod
    def parse(cls, page: dict, checkpoint: int) -> EventPage:
        next_checkpoint = page.get("checkPoint")
        has_next = page.get("hasNext")
        updated = page.get("updated")
        deleted = page.get("deleted")
        if (
            type(next_checkpoint) is not int
            or next_checkpoint < checkpoint
            or type(has_next) is not bool
            or not isinstance(updated, list)
            or not isinstance(deleted, list)
            or (has_next and next_checkpoint == checkpoint)
        ):
            raise InvalidSyncPage("invalid event page")
        documents = []
        for event in updated:
            if (
                not isinstance(event, dict)
                or not isinstance(event.get("id"), str)
                or not event["id"]
            ):
                raise InvalidSyncPage("invalid updated event")
            document = event.get("document")
            if (
                not isinstance(document, dict)
                or not isinstance(document.get("data"), dict)
                or HealthCache.document_id(document) != event["id"]
            ):
                raise InvalidSyncPage("invalid updated document")
            documents.append(document)
        deleted_ids = []
        for event in deleted:
            if (
                not isinstance(event, dict)
                or not isinstance(event.get("id"), str)
                or not event["id"]
                or type(event.get("documentDeletedAt")) is not int
                or type(event.get("serverPublishedAt")) is not int
            ):
                raise InvalidSyncPage("invalid deleted event")
            deleted_ids.append(event["id"])
        if set(deleted_ids) & {event["id"] for event in updated}:
            raise InvalidSyncPage("conflicting events on one page")
        return cls(documents, deleted_ids, next_checkpoint, has_next)


class CacheSynchronizer:
    def __init__(
        self,
        cache: HealthCache,
        data_client,
        *,
        cloud_authorization: str,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self.cache = cache
        self.data_client = data_client
        self.cloud_authorization = cloud_authorization
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))

    def sync(
        self, manifests: Iterable[ManifestInfo], *, max_age_ms: int = 0, force: bool = False
    ) -> dict:
        with SidecarLock(self.cache.path.with_name(self.cache.path.name + ".sync.lock")):
            return self._sync(manifests, max_age_ms=max_age_ms, force=force)

    def _bootstrap(self, manifest: ManifestInfo, result: dict) -> int:
        progress = self.cache.snapshot_progress(manifest.manifest_id, manifest.schema_revision)
        token, snapshot_checkpoint = progress if progress else (None, None)
        seen_tokens = {token} if token else set()
        while True:
            page = self.data_client.list_documents(
                manifest_id=manifest.manifest_id,
                schema_revision=manifest.schema_revision,
                cloud_authorization=self.cloud_authorization,
                limit=1000,
                page_token=token,
            )
            snapshot = SnapshotPage.parse(page, snapshot_checkpoint, seen_tokens)
            snapshot_checkpoint = snapshot.started
            result["written_records"] += self.cache.snapshot_page(
                manifest.manifest_id,
                manifest.schema_revision,
                snapshot.documents,
                snapshot.started,
                snapshot.next_token,
            )
            result["fetched_records"] += len(snapshot.documents)
            if snapshot.next_token is None:
                break
            seen_tokens.add(snapshot.next_token)
            token = snapshot.next_token
        return snapshot_checkpoint

    def _pull_changes(self, manifest: ManifestInfo, checkpoint: int, result: dict) -> None:
        while True:
            page = self.data_client.list_events(
                manifest_id=manifest.manifest_id,
                schema_revision=manifest.schema_revision,
                cloud_authorization=self.cloud_authorization,
                limit=1000,
                checkpoint=checkpoint,
            )
            events = EventPage.parse(page, checkpoint)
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
            checkpoint = events.checkpoint
            if not events.has_next:
                break

    def _sync(
        self,
        manifests: Iterable[ManifestInfo],
        *,
        max_age_ms: int = 0,
        force: bool = False,
    ) -> dict:
        result = {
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
        for manifest in manifests:
            status = self.cache.sync_status(manifest.manifest_id)
            if (
                not force
                and status
                and self.cache.checkpoint(manifest.manifest_id, manifest.schema_revision)
                is not None
                and status["schema_revision"] == manifest.schema_revision
                and status["error"] is None
                and now - status["last_sync_ms"] <= max_age_ms
            ):
                result["skipped_fresh"] += 1
                continue
            try:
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
            except SamsungHealthCloudError as exc:
                if "HTTP 404" in str(exc):
                    message = "unavailable: HTTP 404"
                    self.cache.mark_synced(
                        manifest.manifest_id,
                        schema_revision=manifest.schema_revision,
                        synced_at=now,
                        record_count=self.cache.total_records(manifest.manifest_id),
                        error=message,
                    )
                    result["unavailable_manifests"] += 1
                    continue
                budget_exhausted = isinstance(exc, DownloadBudgetExceeded)
                message = (
                    "download budget exhausted"
                    if budget_exhausted
                    else "invalid cloud sync page"
                    if isinstance(exc, InvalidSyncPage)
                    else "SamsungHealthCloudError: sync failed"
                )
                self.cache.mark_synced(
                    manifest.manifest_id,
                    schema_revision=manifest.schema_revision,
                    synced_at=now,
                    record_count=self.cache.total_records(manifest.manifest_id),
                    error=message,
                )
                result["failed_manifests"] += 1
                result["errors"].append({"manifest_id": manifest.manifest_id, "error": message})
                if budget_exhausted:
                    break
            except Exception as exc:  # noqa: BLE001 - per-manifest isolation; never include request/token details
                message = f"{type(exc).__name__}: sync failed"
                self.cache.mark_synced(
                    manifest.manifest_id,
                    schema_revision=manifest.schema_revision,
                    synced_at=now,
                    record_count=self.cache.total_records(manifest.manifest_id),
                    error=message,
                )
                result["failed_manifests"] += 1
                result["errors"].append({"manifest_id": manifest.manifest_id, "error": message})
        return result

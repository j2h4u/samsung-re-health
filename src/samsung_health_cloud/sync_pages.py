from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from .exceptions import DocumentRequestError, SamsungHealthCloudError, SavedSnapshotCursorRejected
from .models import ManifestInfo, document_id


class InvalidSyncPage(SamsungHealthCloudError):
    """A cloud response cannot safely advance the sync checkpoint."""


def _valid_snapshot_documents(documents: list) -> bool:
    return all(isinstance(doc, dict) and isinstance(doc.get("data"), dict) for doc in documents)


@dataclass(frozen=True)
class SnapshotPage:
    documents: list[dict]
    started: int
    next_token: str | None

    @classmethod
    def parse(cls, page: dict, started: int | None) -> SnapshotPage:
        documents = page.get("documents")
        timestamp = page.get("pagingStartedAt")
        has_next = page.get("hasNext")
        if (
            not isinstance(documents, list)
            or not _valid_snapshot_documents(documents)
            or type(timestamp) is not int
            or timestamp < 0
            or type(has_next) is not bool
            or (started is not None and started != timestamp)
        ):
            raise InvalidSyncPage("invalid snapshot page")
        token = page.get("nextPageToken") if has_next else None
        if has_next and (not isinstance(token, str) or not token):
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
        documents = _updated_documents(updated)
        deleted_ids = _deleted_ids(deleted)
        if set(deleted_ids) & {event["id"] for event in updated}:
            raise InvalidSyncPage("conflicting events on one page")
        return cls(documents, deleted_ids, next_checkpoint, has_next)


def _updated_documents(updated: list) -> list[dict]:
    documents = []
    for event in updated:
        if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]:
            raise InvalidSyncPage("invalid updated event")
        document = event.get("document")
        if (
            not isinstance(document, dict)
            or not isinstance(document.get("data"), dict)
            or document_id(document) != event["id"]
        ):
            raise InvalidSyncPage("invalid updated document")
        documents.append(document)
    return documents


def _deleted_ids(deleted: list) -> list[str]:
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
    return deleted_ids


def snapshot_pages(
    data_client, manifest: ManifestInfo, authorization: str, progress: tuple[str, int] | None
) -> Iterator[SnapshotPage]:
    token, started = progress or (None, None)
    while True:
        try:
            page = data_client.list_documents(
                manifest_id=manifest.manifest_id,
                schema_revision=manifest.schema_revision,
                cloud_authorization=authorization,
                limit=1000,
                page_token=token,
            )
        except DocumentRequestError as exc:
            if token is not None and exc.status_code in (400, 404, 410):
                raise SavedSnapshotCursorRejected("saved snapshot cursor rejected") from exc
            raise
        snapshot = SnapshotPage.parse(page, started)
        yield snapshot
        if snapshot.next_token is None:
            return
        started = snapshot.started
        token = snapshot.next_token


def event_pages(
    data_client, manifest: ManifestInfo, authorization: str, checkpoint: int
) -> Iterator[EventPage]:
    while True:
        page = data_client.list_events(
            manifest_id=manifest.manifest_id,
            schema_revision=manifest.schema_revision,
            cloud_authorization=authorization,
            limit=1000,
            checkpoint=checkpoint,
        )
        events = EventPage.parse(page, checkpoint)
        yield events
        if not events.has_next:
            return
        checkpoint = events.checkpoint

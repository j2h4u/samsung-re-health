from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from .auth import SamsungHealthCloudError
from .cache import HealthCache
from .catalog import ManifestInfo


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


def snapshot_pages(
    data_client, manifest: ManifestInfo, authorization: str, progress: tuple[str, int] | None
) -> Iterator[SnapshotPage]:
    token, started = progress if progress else (None, None)
    seen_tokens = {token} if token else set()
    while True:
        page = data_client.list_documents(
            manifest_id=manifest.manifest_id,
            schema_revision=manifest.schema_revision,
            cloud_authorization=authorization,
            limit=1000,
            page_token=token,
        )
        snapshot = SnapshotPage.parse(page, started, seen_tokens)
        yield snapshot
        if snapshot.next_token is None:
            return
        started = snapshot.started
        seen_tokens.add(snapshot.next_token)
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

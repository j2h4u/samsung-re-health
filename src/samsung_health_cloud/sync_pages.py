from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol, cast

from .exceptions import DocumentRequestError, SamsungHealthCloudError, SavedSnapshotCursorRejected
from .models import ManifestInfo, document_id


class PageClient(Protocol):
    def list_documents(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        limit: int,
        page_token: str | None,
    ) -> dict[str, object]: ...

    def list_events(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        limit: int,
        checkpoint: int,
    ) -> dict[str, object]: ...


class InvalidSyncPageError(SamsungHealthCloudError):
    """A cloud response cannot safely advance the sync checkpoint."""


InvalidSyncPage = InvalidSyncPageError


def _snapshot_documents(documents: object) -> list[dict[str, object]]:
    if not isinstance(documents, list) or not all(
        isinstance(doc, dict) and isinstance(cast(dict[str, object], doc).get("data"), dict)
        for doc in cast(list[object], documents)
    ):
        raise InvalidSyncPageError("invalid snapshot page")
    return cast(list[dict[str, object]], documents)


@dataclass(frozen=True)
class SnapshotPage:
    documents: list[dict[str, object]]
    started: int
    next_token: str | None

    @classmethod
    def parse(cls, page: dict[str, object], started: int | None) -> SnapshotPage:
        documents = _snapshot_documents(page.get("documents"))
        timestamp = page.get("pagingStartedAt")
        has_next = page.get("hasNext")
        if (
            type(timestamp) is not int
            or timestamp < 0
            or type(has_next) is not bool
            or (started is not None and started != timestamp)
        ):
            raise InvalidSyncPageError("invalid snapshot page")
        token = page.get("nextPageToken") if has_next else None
        if has_next and (not isinstance(token, str) or not token):
            raise InvalidSyncPageError("invalid snapshot pagination")
        return cls(documents, timestamp, cast(str | None, token))


@dataclass(frozen=True)
class EventPage:
    documents: list[dict[str, object]]
    deleted_ids: list[str]
    checkpoint: int
    has_next: bool

    @classmethod
    def parse(cls, page: dict[str, object], checkpoint: int) -> EventPage:
        next_checkpoint = page.get("checkPoint")
        has_next = page.get("hasNext")
        updated = page.get("updated")
        deleted = page.get("deleted")
        if (
            type(next_checkpoint) is not int
            or next_checkpoint < checkpoint
            or type(has_next) is not bool
        ):
            raise InvalidSyncPageError("invalid event page")
        if (
            not isinstance(updated, list)
            or not isinstance(deleted, list)
            or (has_next and next_checkpoint == checkpoint)
        ):
            raise InvalidSyncPageError("invalid event page")
        documents = _updated_documents(cast(list[object], updated))
        deleted_ids = _deleted_ids(cast(list[object], deleted))
        if set(deleted_ids) & {event["id"] for event in cast(list[dict[str, object]], updated)}:
            raise InvalidSyncPageError("conflicting events on one page")
        return cls(documents, deleted_ids, next_checkpoint, has_next)


def _updated_documents(updated: list[object]) -> list[dict[str, object]]:
    documents: list[dict[str, object]] = []
    for item in updated:
        if not isinstance(item, dict):
            raise InvalidSyncPageError("invalid updated event")
        event = cast(dict[str, object], item)
        if not isinstance(event.get("id"), str) or not event["id"]:
            raise InvalidSyncPageError("invalid updated event")
        document = event.get("document")
        if (
            not isinstance(document, dict)
            or not isinstance(cast(dict[str, object], document).get("data"), dict)
            or document_id(cast(dict[str, object], document)) != event["id"]
        ):
            raise InvalidSyncPageError("invalid updated document")
        documents.append(cast(dict[str, object], document))
    return documents


def _deleted_ids(deleted: list[object]) -> list[str]:
    deleted_ids: list[str] = []
    for item in deleted:
        if not isinstance(item, dict):
            raise InvalidSyncPageError("invalid deleted event")
        event = cast(dict[str, object], item)
        if (
            not isinstance(event.get("id"), str)
            or not event["id"]
            or type(event.get("documentDeletedAt")) is not int
            or type(event.get("serverPublishedAt")) is not int
        ):
            raise InvalidSyncPageError("invalid deleted event")
        deleted_ids.append(cast(str, event["id"]))
    return deleted_ids


def snapshot_pages(
    data_client: PageClient,
    manifest: ManifestInfo,
    authorization: str,
    progress: tuple[str, int] | None,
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
    data_client: PageClient, manifest: ManifestInfo, authorization: str, checkpoint: int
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

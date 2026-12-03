from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Literal, cast

from .cache_snapshot import projection_snapshot
from .exceptions import DuplicateSnapshotCursor, SamsungHealthCloudError
from .file_lock import SidecarLock, lock_is_held
from .metric_forms import SCALAR_TIME_FIELDS
from .models import ManifestInfo, document_id
from .projection_limits import DEADLINE_SECONDS, MAX_BYTES, MAX_DOCUMENTS

_MAX_ENVELOPE_PAGE_SIZE = 10_000


def _record_data(envelope_json: str) -> dict[str, object]:
    envelope = cast("dict[str, object]", json.loads(envelope_json))
    data = envelope.get("data")
    return cast("dict[str, object]", data) if isinstance(data, dict) else {}


def _checkpoint_valid(manifest: ManifestInfo, checkpoint: sqlite3.Row | None) -> bool:
    if not checkpoint:
        return False
    fields = cast("Mapping[str, object]", checkpoint)
    value = fields["checkpoint"]
    return (
        type(value) is int and value >= 0 and fields["schema_revision"] == manifest.schema_revision
    )


def _staged_metadata_valid(
    manifest: ManifestInfo,
    staged: sqlite3.Row | None,
    state: sqlite3.Row | None,
    checkpoint: sqlite3.Row | None,
    count: int,
) -> bool:
    if not staged or ManifestInfo(*cast("tuple[str, int, int, str]", tuple(staged))) != manifest:
        return False
    if not state:
        return False
    fields = dict(cast("Mapping[str, object]", state))
    if (
        "unfinished" not in fields
        or fields["unfinished"] != 0
        or fields["error"] is not None
        or fields["schema_revision"] != manifest.schema_revision
        or fields["record_count"] != count
    ):
        return False
    return _checkpoint_valid(manifest, checkpoint)


def _migrate_legacy(db: sqlite3.Connection) -> None:
    columns = {
        cast("str", row[1])
        for row in cast("Iterator[sqlite3.Row]", iter(db.execute("PRAGMA table_info(documents)")))
    }
    state_columns = {
        cast("str", row[1])
        for row in cast("Iterator[sqlite3.Row]", iter(db.execute("PRAGMA table_info(sync_state)")))
    }
    if (
        not {"has_files", "has_download_urls"} <= columns
        or "last_successful_sync_ms" not in state_columns
        or "unfinished" not in state_columns
    ):
        db.execute("BEGIN IMMEDIATE")
        columns = {
            cast("str", row[1])
            for row in cast(
                "Iterator[sqlite3.Row]", iter(db.execute("PRAGMA table_info(documents)"))
            )
        }
        state_columns = {
            cast("str", row[1])
            for row in cast(
                "Iterator[sqlite3.Row]", iter(db.execute("PRAGMA table_info(sync_state)"))
            )
        }
    _upgrade_legacy_columns(db, columns, state_columns)


def _upgrade_legacy_columns(
    db: sqlite3.Connection, columns: set[str], state_columns: set[str]
) -> None:
    if "has_files" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN has_files INTEGER NOT NULL DEFAULT 0")
        db.execute(
            "UPDATE documents SET has_files = CASE WHEN json_array_length(json_extract(envelope_json, '$.files')) > 0 THEN 1 ELSE 0 END"
        )
    if "has_download_urls" not in columns:
        db.execute("ALTER TABLE documents ADD COLUMN has_download_urls INTEGER NOT NULL DEFAULT 0")
        db.execute(
            "UPDATE documents SET has_download_urls = CASE WHEN json_array_length(json_extract(envelope_json, '$.downloadUrls')) > 0 THEN 1 ELSE 0 END"
        )
    if "last_successful_sync_ms" not in state_columns:
        db.execute("ALTER TABLE sync_state ADD COLUMN last_successful_sync_ms INTEGER")
        db.execute(
            "UPDATE sync_state SET last_successful_sync_ms = last_sync_ms WHERE error IS NULL"
        )
    if "unfinished" not in state_columns:
        db.execute("ALTER TABLE sync_state ADD COLUMN unfinished INTEGER NOT NULL DEFAULT 1")


class HealthCache:
    """Private SQLite cache of Samsung Health cloud envelopes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        Path(path.parent).chmod(0o700)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, uri=True)
        try:
            connection.row_factory = sqlite3.Row
            if (
                cast("str", connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                != "wal"
            ):
                with self.publication_lock(exclusive=True):
                    if (
                        cast("str", connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                        != "wal"
                    ):
                        connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            return connection
        except BaseException:
            connection.close()
            raise

    def _initialize(self) -> None:
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS manifests (
                    manifest_id TEXT PRIMARY KEY, schema_revision INTEGER NOT NULL,
                    manifest_version INTEGER NOT NULL, push_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS documents (
                    manifest_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    start_time INTEGER,
                    end_time INTEGER,
                    create_time INTEGER,
                    update_time INTEGER,
                    envelope_json TEXT NOT NULL,
                    need_to_decrypt INTEGER NOT NULL DEFAULT 0,
                    has_files INTEGER NOT NULL DEFAULT 0,
                    has_download_urls INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (manifest_id, document_id)
                );
                CREATE INDEX IF NOT EXISTS documents_time
                    ON documents(manifest_id, start_time, end_time);
                CREATE INDEX IF NOT EXISTS documents_end_time
                    ON documents(manifest_id, end_time, start_time);
                CREATE INDEX IF NOT EXISTS documents_update
                    ON documents(manifest_id, update_time);
                CREATE TABLE IF NOT EXISTS sync_checkpoints (
                    manifest_id TEXT PRIMARY KEY, checkpoint INTEGER NOT NULL, schema_revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_snapshots (
                    manifest_id TEXT PRIMARY KEY, schema_revision INTEGER NOT NULL,
                    page_token TEXT NOT NULL, started INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_snapshot_cursors (
                    manifest_id TEXT NOT NULL, digest BLOB NOT NULL,
                    PRIMARY KEY (manifest_id, digest)
                );
                CREATE TABLE IF NOT EXISTS sync_state (
                    manifest_id TEXT PRIMARY KEY,
                    schema_revision INTEGER NOT NULL,
                    last_sync_ms INTEGER NOT NULL,
                    record_count INTEGER NOT NULL,
                    error TEXT,
                    unfinished INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            _migrate_legacy(db)
            db.execute(
                "CREATE INDEX IF NOT EXISTS documents_inventory ON documents"
                "(manifest_id, need_to_decrypt, has_files, has_download_urls)"
            )
        Path(self.path).chmod(0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.path}{suffix}")
            if sidecar.exists():
                Path(sidecar).chmod(0o600)

    def projection_snapshot(self, *, deadline: float, timeout: float):
        return projection_snapshot(self.path, deadline=deadline, timeout=timeout)

    @contextmanager
    def hold_wal_sidecars(self) -> Iterator[None]:
        """Keep WAL sidecars available to read-only metadata consumers."""
        with closing(self._connect()) as db:
            db.execute("SELECT 1 FROM manifests LIMIT 1").fetchall()
            yield

    def sync_lock(self):
        return SidecarLock(self.path.with_name(self.path.name + ".sync.lock"))

    def sync_in_progress(self) -> bool | None:
        return lock_is_held(self.path.with_name(self.path.name + ".sync.lock"))

    def publication_lock(self, *, exclusive: bool = False):
        # Compound reads span connections; this lock excludes only publication, not network sync.
        return SidecarLock(
            self.path.with_name(self.path.name + ".publication.lock"), exclusive=exclusive
        )

    def catalog_exists(self) -> bool:
        with closing(self._connect()) as db, db:
            return db.execute("SELECT 1 FROM manifests LIMIT 1").fetchone() is not None

    def load(self) -> list[ManifestInfo]:
        with closing(self._connect()) as db, db:
            rows = db.execute("SELECT * FROM manifests ORDER BY manifest_id").fetchall()
        if not rows:
            raise SamsungHealthCloudError("local Samsung Health manifest catalog is missing")
        return [
            ManifestInfo(*cast("tuple[str, int, int, str]", tuple(row)))
            for row in cast("list[sqlite3.Row]", rows)
        ]

    def publish_stream(
        self, stage: Path, manifest: ManifestInfo
    ) -> Literal["published", "already_active"]:
        """Publish a completed staged stream into an empty live stream, atomically."""
        if not stage.is_file() or stage.resolve() == self.path.resolve():
            raise SamsungHealthCloudError("invalid staged cache")
        with ExitStack() as locks:
            for path in sorted((self.path.resolve(), stage.resolve())):
                locks.enter_context(SidecarLock(path.with_name(path.name + ".sync.lock")))
            locks.enter_context(self.publication_lock(exclusive=True))
            with closing(self._connect()) as db, db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("ATTACH DATABASE ? AS stage", (stage.resolve().as_uri() + "?mode=ro",))
                db.execute("BEGIN IMMEDIATE")
                staged = self._validate_staged_stream(db, manifest)
                if self._stream_is_active(db, manifest):
                    return "already_active"
                self._copy_staged_stream(db, manifest, staged)
                return "published"

    def _validate_staged_stream(
        self, db: sqlite3.Connection, manifest: ManifestInfo
    ) -> sqlite3.Row:
        mid = manifest.manifest_id
        staged = cast(
            "sqlite3.Row | None",
            db.execute("SELECT * FROM stage.manifests WHERE manifest_id = ?", (mid,)).fetchone(),
        )
        state = cast(
            "sqlite3.Row | None",
            db.execute("SELECT * FROM stage.sync_state WHERE manifest_id = ?", (mid,)).fetchone(),
        )
        checkpoint = cast(
            "sqlite3.Row | None",
            db.execute(
                "SELECT * FROM stage.sync_checkpoints WHERE manifest_id = ?", (mid,)
            ).fetchone(),
        )
        count = cast(
            "int",
            db.execute(
                "SELECT count(*) FROM stage.documents WHERE manifest_id = ?", (mid,)
            ).fetchone()[0],
        )
        if (
            not _staged_metadata_valid(manifest, staged, state, checkpoint, count)
            or db.execute(
                "SELECT 1 FROM stage.documents WHERE manifest_id = ? AND "
                "CASE WHEN json_valid(envelope_json) THEN "
                "coalesce(json_type(envelope_json, '$.data') != 'object', 1) ELSE 1 END LIMIT 1",
                (mid,),
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM stage.sync_snapshots WHERE manifest_id = ?", (mid,)
            ).fetchone()
        ):
            raise SamsungHealthCloudError("staged stream is incomplete or mismatched")
        return cast("sqlite3.Row", staged)

    def _stream_is_active(self, db: sqlite3.Connection, manifest: ManifestInfo) -> bool:
        mid = manifest.manifest_id
        old = cast(
            "sqlite3.Row | None",
            db.execute("SELECT * FROM manifests WHERE manifest_id = ?", (mid,)).fetchone(),
        )
        live_checkpoint = cast(
            "sqlite3.Row | None",
            db.execute("SELECT * FROM sync_checkpoints WHERE manifest_id = ?", (mid,)).fetchone(),
        )
        live_state = cast(
            "sqlite3.Row | None",
            db.execute("SELECT * FROM sync_state WHERE manifest_id = ?", (mid,)).fetchone(),
        )
        return bool(
            old
            and ManifestInfo(*cast("tuple[str, int, int, str]", tuple(old))) == manifest
            and live_checkpoint
            and live_checkpoint["schema_revision"] == manifest.schema_revision
            and live_state
            and live_state["schema_revision"] == manifest.schema_revision
        )

    def _copy_staged_stream(
        self, db: sqlite3.Connection, manifest: ManifestInfo, staged: sqlite3.Row
    ) -> None:
        mid = manifest.manifest_id
        for table in ("documents", "sync_state", "sync_checkpoints", "sync_snapshots"):
            # Table names come from this fixed tuple; the manifest ID is bound.
            if db.execute(
                f"SELECT 1 FROM {table} WHERE manifest_id = ? LIMIT 1",  # noqa: S608
                (mid,),
            ).fetchone():
                raise SamsungHealthCloudError(
                    "live stream is not empty; publication requires a fresh stream"
                )
        db.execute(
            "INSERT INTO sync_state (manifest_id, schema_revision, last_sync_ms, record_count, error, last_successful_sync_ms, unfinished) "
            "SELECT manifest_id, schema_revision, last_sync_ms, record_count, error, last_successful_sync_ms, unfinished "
            "FROM stage.sync_state WHERE manifest_id = ?",
            (mid,),
        )
        for table in ("documents", "sync_checkpoints"):
            db.execute(
                f"INSERT INTO {table} SELECT * FROM stage.{table} WHERE manifest_id = ?",  # noqa: S608 - table is chosen from the fixed tuple above
                (mid,),
            )
        db.execute("INSERT OR REPLACE INTO manifests VALUES (?, ?, ?, ?)", tuple(staged))

    document_id = staticmethod(document_id)

    def upsert_documents(self, manifest_id: str, envelopes: Iterable[dict[str, object]]) -> int:
        with closing(self._connect()) as db, db:
            return self._upsert_documents(db, manifest_id, envelopes)

    def _upsert_documents(
        self, db: sqlite3.Connection, manifest_id: str, envelopes: Iterable[dict[str, object]]
    ) -> int:
        time_field = SCALAR_TIME_FIELDS.get(manifest_id)
        rows = [self._document_row(manifest_id, envelope, time_field) for envelope in envelopes]
        if not rows:
            return 0
        before = db.total_changes
        db.executemany(
            """
                INSERT INTO documents (
                    manifest_id, document_id, start_time, end_time, create_time,
                    update_time, envelope_json, need_to_decrypt,
                    has_files, has_download_urls
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(manifest_id, document_id) DO UPDATE SET
                    start_time=excluded.start_time,
                    end_time=excluded.end_time,
                    create_time=excluded.create_time,
                    update_time=excluded.update_time,
                    envelope_json=excluded.envelope_json,
                    need_to_decrypt=excluded.need_to_decrypt,
                    has_files=excluded.has_files,
                    has_download_urls=excluded.has_download_urls
                WHERE documents.envelope_json IS NOT excluded.envelope_json
                """,
            rows,
        )
        return db.total_changes - before

    def _document_row(
        self, manifest_id: str, envelope: dict[str, object], time_field: str | None
    ) -> tuple[object, ...]:
        raw_data = envelope.get("data")
        data = cast("dict[str, object]", raw_data) if isinstance(raw_data, dict) else {}
        start_time = (
            data.get(time_field)
            if time_field
            else data.get("start_time", data.get("day_time", data.get("create_time")))
        )
        return (
            manifest_id,
            self.document_id(envelope),
            start_time,
            data.get("end_time", start_time),
            data.get("create_time"),
            data.get("update_time", data.get("create_time")),
            json.dumps(
                envelope,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
            int(envelope.get("needToDecrypt") is True),
            int(isinstance(envelope.get("files"), list) and bool(envelope["files"])),
            int(isinstance(envelope.get("downloadUrls"), list) and bool(envelope["downloadUrls"])),
        )

    def checkpoint(self, manifest_id: str, schema_revision: int | None = None) -> int | None:
        with closing(self._connect()) as db, db:
            row = cast(
                "sqlite3.Row | None",
                db.execute(
                    "SELECT checkpoint, schema_revision FROM sync_checkpoints WHERE manifest_id = ?",
                    (manifest_id,),
                ).fetchone(),
            )
            return (
                cast("int", row[0])
                if row and (schema_revision is None or row[1] == schema_revision)
                else None
            )

    def snapshot_progress(self, manifest_id: str, schema_revision: int) -> tuple[str, int] | None:
        with closing(self._connect()) as db, db:
            row = cast(
                "sqlite3.Row | None",
                db.execute(
                    "SELECT page_token, started FROM sync_snapshots WHERE manifest_id = ? AND schema_revision = ?",
                    (manifest_id, schema_revision),
                ).fetchone(),
            )
            return (cast("str", row[0]), cast("int", row[1])) if row else None

    def snapshot_page(
        self,
        manifest_id: str,
        schema_revision: int,
        documents: list[dict[str, object]],
        started: int,
        next_token: str | None,
    ) -> int:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = cast(
                "sqlite3.Row | None",
                db.execute(
                    "SELECT schema_revision, page_token, started FROM sync_snapshots WHERE manifest_id = ?",
                    (manifest_id,),
                ).fetchone(),
            )
            if previous and (previous[0], previous[2]) == (schema_revision, started):
                db.execute(
                    "INSERT OR IGNORE INTO sync_snapshot_cursors VALUES (?, ?)",
                    (
                        manifest_id,
                        hashlib.sha256(cast("str", previous[1]).encode("utf-8")).digest(),
                    ),
                )
            else:
                db.execute(
                    "DELETE FROM sync_snapshot_cursors WHERE manifest_id = ?", (manifest_id,)
                )
            if next_token:
                digest = hashlib.sha256(next_token.encode("utf-8")).digest()
                inserted = db.execute(
                    "INSERT OR IGNORE INTO sync_snapshot_cursors VALUES (?, ?)",
                    (manifest_id, digest),
                ).rowcount
                if not inserted:
                    raise DuplicateSnapshotCursor("duplicate snapshot cursor")
            written = self._upsert_documents(db, manifest_id, documents)
            if next_token:
                db.execute(
                    "INSERT OR REPLACE INTO sync_snapshots VALUES (?, ?, ?, ?)",
                    (manifest_id, schema_revision, next_token, started),
                )
            else:
                db.execute(
                    "INSERT OR REPLACE INTO sync_checkpoints VALUES (?, ?, ?)",
                    (manifest_id, started, schema_revision),
                )
                db.execute("DELETE FROM sync_snapshots WHERE manifest_id = ?", (manifest_id,))
                db.execute(
                    "DELETE FROM sync_snapshot_cursors WHERE manifest_id = ?", (manifest_id,)
                )
            return written

    def apply_events(
        self,
        manifest_id: str,
        documents: list[dict[str, object]],
        deleted_ids: list[str],
        checkpoint: int,
        schema_revision: int,
    ) -> tuple[int, int]:
        with closing(self._connect()) as db, db:
            written = self._upsert_documents(db, manifest_id, documents)
            deleted = 0
            for document_id in deleted_ids:
                deleted += db.execute(
                    "DELETE FROM documents WHERE manifest_id = ? AND document_id = ?",
                    (manifest_id, document_id),
                ).rowcount
            db.execute(
                "INSERT OR REPLACE INTO sync_checkpoints VALUES (?, ?, ?)",
                (manifest_id, checkpoint, schema_revision),
            )
            return written, deleted

    def records(
        self,
        manifest_id: str,
        *,
        since_ms: int,
        until_ms: int,
        limit: int = -1,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        with closing(self._connect()) as db, db:
            rows = db.execute(
                """
                SELECT envelope_json FROM documents
                WHERE manifest_id = ?
                  AND end_time >= ?
                  AND start_time <= ?
                ORDER BY start_time, document_id
                LIMIT ? OFFSET ?
                """,
                (manifest_id, since_ms, until_ms, limit, offset),
            ).fetchall()
        return [
            _record_data(cast("str", row["envelope_json"]))
            for row in cast("list[sqlite3.Row]", rows)
        ]

    def iter_records(
        self, manifest_id: str, *, since_ms: int, until_ms: int, scan_all: bool = False
    ) -> Iterator[dict[str, object]]:
        with closing(self._connect()) as db, db:
            sql = "SELECT envelope_json FROM documents WHERE manifest_id = ?"
            params = (manifest_id,)
            if not scan_all:
                sql += " AND end_time >= ? AND start_time <= ?"
                params += (since_ms, until_ms)
            rows = cast("Iterator[sqlite3.Row]", iter(db.execute(sql, params)))
            size = 0
            deadline = time.monotonic() + DEADLINE_SECONDS
            for count, row in enumerate(rows, 1):
                envelope_json = cast("str", row["envelope_json"])
                if scan_all:
                    size += len(envelope_json.encode())
                    if count > MAX_DOCUMENTS or size > MAX_BYTES or time.monotonic() >= deadline:
                        raise SamsungHealthCloudError(
                            "Measurement projection input budget exceeded"
                        )
                yield _record_data(envelope_json)

    def begin_sync(self, manifest_id: str, schema_revision: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO sync_state (manifest_id, schema_revision, last_sync_ms, record_count, error, unfinished) "
                "VALUES (?, ?, 0, 0, 'sync incomplete', 1) "
                "ON CONFLICT(manifest_id) DO UPDATE SET unfinished=1",
                (manifest_id, schema_revision),
            )

    def mark_synced(
        self,
        manifest_id: str,
        *,
        schema_revision: int,
        synced_at: int,
        record_count: int,
        error: str | None = None,
    ) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO sync_state(manifest_id, schema_revision, last_sync_ms, record_count, error, last_successful_sync_ms, unfinished)
                VALUES (?, ?, ?, ?, ?, CASE WHEN ? IS NULL THEN ? END, CASE WHEN ? IS NULL THEN 0 ELSE 1 END)
                ON CONFLICT(manifest_id) DO UPDATE SET
                    schema_revision=excluded.schema_revision,
                    last_sync_ms=excluded.last_sync_ms,
                    record_count=excluded.record_count,
                    error=excluded.error,
                    last_successful_sync_ms=CASE WHEN excluded.error IS NULL THEN excluded.last_sync_ms ELSE sync_state.last_successful_sync_ms END,
                    unfinished=excluded.unfinished
                """,
                (
                    manifest_id,
                    schema_revision,
                    synced_at,
                    record_count,
                    error,
                    error,
                    synced_at,
                    error,
                ),
            )

    def sync_status(self, manifest_id: str) -> dict[str, object] | None:
        with closing(self._connect()) as db, db:
            row = cast(
                "sqlite3.Row | None",
                db.execute(
                    "SELECT last_sync_ms, schema_revision, record_count, error, unfinished FROM sync_state WHERE manifest_id = ?",
                    (manifest_id,),
                ).fetchone(),
            )
        return dict(cast("Mapping[str, object]", row)) if row else None

    def envelopes(
        self,
        manifest_id: str,
        *,
        since_ms: int,
        until_ms: int,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        if not 1 <= limit <= _MAX_ENVELOPE_PAGE_SIZE:
            raise ValueError("limit must be between 1 and 10000")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        with closing(self._connect()) as db, db:
            rows = db.execute(
                """
                SELECT envelope_json FROM documents
                WHERE manifest_id = ? AND end_time >= ? AND start_time <= ?
                ORDER BY start_time DESC
                LIMIT ? OFFSET ?
                """,
                (manifest_id, since_ms, until_ms, limit, offset),
            ).fetchall()
        return [
            cast("dict[str, object]", json.loads(cast("str", row["envelope_json"])))
            for row in cast("list[sqlite3.Row]", rows)
        ]

    def manifest_inventory(self, manifest_id: str) -> dict[str, object]:
        with closing(self._connect()) as db, db:
            summary = cast(
                "sqlite3.Row",
                db.execute(
                    """
                SELECT COUNT(*) AS records,
                       SUM(need_to_decrypt) AS encrypted_records,
                       SUM(has_files) AS records_with_files,
                       SUM(has_download_urls) AS records_with_download_urls,
                       MIN(start_time) AS earliest_ms,
                       MAX(end_time) AS latest_ms
                FROM documents WHERE manifest_id = ?
                """,
                    (manifest_id,),
                ).fetchone(),
            )
            field_rows = db.execute(
                """
                SELECT DISTINCT fields.key
                FROM documents, json_each(documents.envelope_json, '$.data') AS fields
                WHERE manifest_id = ? AND json_type(documents.envelope_json, '$.data') = 'object'
                ORDER BY fields.key
                """,
                (manifest_id,),
            ).fetchall()
        values = cast("Mapping[str, object]", summary)
        return {
            "manifest_id": manifest_id,
            "records": int(cast("int | None", values["records"]) or 0),
            "encrypted_records": int(cast("int | None", values["encrypted_records"]) or 0),
            "records_with_files": int(cast("int | None", values["records_with_files"]) or 0),
            "records_with_download_urls": int(
                cast("int | None", values["records_with_download_urls"]) or 0
            ),
            "earliest_ms": values["earliest_ms"],
            "latest_ms": values["latest_ms"],
            "fields": [cast("object", row["key"]) for row in cast("list[sqlite3.Row]", field_rows)],
        }

    def manifests_with_records(self) -> set[str]:
        with closing(self._connect()) as db, db:
            return {
                cast("str", row[0])
                for row in cast(
                    "Iterator[sqlite3.Row]",
                    iter(db.execute("SELECT DISTINCT manifest_id FROM documents")),
                )
            }

    def known_manifest_ids(self) -> set[str]:
        with closing(self._connect()) as db, db:
            return {
                cast("str", row[0])
                for row in cast(
                    "Iterator[sqlite3.Row]",
                    iter(
                        db.execute(
                            "SELECT manifest_id FROM manifests UNION "
                            "SELECT manifest_id FROM (SELECT DISTINCT manifest_id FROM documents)"
                        )
                    ),
                )
            }

    def numeric_fields(self, manifest_id: str, fields: list[str]) -> set[str]:
        if not fields:
            return set()
        placeholders = ", ".join("?" for _ in fields)
        with closing(self._connect()) as db, db:
            # Placeholders contain only generated question marks; field names are bound.
            rows = db.execute(
                "SELECT DISTINCT fields.key FROM documents, json_each(documents.envelope_json, '$.data') AS fields "  # noqa: S608
                f"WHERE manifest_id = ? AND fields.key IN ({placeholders}) "
                "AND fields.type IN ('integer', 'real') AND fields.value > -1e999 AND fields.value < 1e999",
                (manifest_id, *fields),
            )
            return {cast("str", row[0]) for row in cast("Iterator[sqlite3.Row]", iter(rows))}

    def has_field_value(
        self,
        manifest_id: str,
        field: str,
        *,
        numeric: bool = False,
        missing_value: int | None = None,
    ) -> bool:
        condition = (
            "fields.type IN ('integer', 'real') AND fields.value > -1e999 AND fields.value < 1e999"
            if numeric
            else "fields.type NOT IN ('null', 'array', 'object')"
        )
        params = (manifest_id, field)
        if missing_value is not None:
            condition += " AND fields.value != ?"
            params += (missing_value,)
        with closing(self._connect()) as db, db:
            # The condition consists only of fixed SQL fragments; values are bound.
            return (
                db.execute(
                    "SELECT 1 FROM documents, json_each(documents.envelope_json, '$.data') AS fields "  # noqa: S608
                    f"WHERE manifest_id = ? AND fields.key = ? AND {condition} LIMIT 1",
                    params,
                ).fetchone()
                is not None
            )

    def global_inventory(self) -> dict[str, int]:
        with closing(self._connect()) as db, db:
            row = cast(
                "sqlite3.Row",
                db.execute(
                    """
                SELECT COUNT(*) AS manifests_with_records,
                       SUM(records) AS records,
                       SUM(encrypted_records) AS encrypted_records,
                       SUM(records_with_files) AS records_with_files,
                       SUM(records_with_download_urls) AS records_with_download_urls
                FROM (
                    SELECT COUNT(*) AS records,
                           SUM(need_to_decrypt) AS encrypted_records,
                           SUM(has_files) AS records_with_files,
                           SUM(has_download_urls) AS records_with_download_urls
                    FROM documents GROUP BY manifest_id
                )
                """
                ).fetchone(),
            )
        values = dict(cast("Mapping[str, int | None]", row))
        return {key: int(value or 0) for key, value in values.items()}

    def all_sync_status(self) -> list[dict[str, object]]:
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT manifest_id, last_sync_ms, last_successful_sync_ms, schema_revision, record_count, error, unfinished FROM sync_state ORDER BY manifest_id"
            ).fetchall()
        return [dict(cast("Mapping[str, object]", row)) for row in cast("list[sqlite3.Row]", rows)]

    def total_records(self, manifest_id: str | None = None) -> int:
        query = "SELECT COUNT(*) FROM documents"
        params: tuple[str, ...] = ()
        if manifest_id is not None:
            query += " WHERE manifest_id = ?"
            params = (manifest_id,)
        with closing(self._connect()) as db, db:
            return int(cast("int", db.execute(query, params).fetchone()[0]))

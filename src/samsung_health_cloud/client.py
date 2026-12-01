from __future__ import annotations

from datetime import date, datetime
from functools import wraps
from typing import Any, Self

import httpx

from .account_operations import sdk_doctor, sdk_status
from .analysis_engine import HealthAnalysisEngine
from .analysis_request import analyze_grouped, analyze_health
from .analytics import HealthAnalytics
from .auth import HealthAuth
from .cache import HealthCache
from .catalog_application import catalog_types, inventory
from .config import HealthConfig
from .data import CloudDataClient
from .exceptions import SamsungHealthCloudError, UsageError
from .filters import parse_instant_ms, parse_until_ms
from .local_records import cached_records
from .scsp import ScspIdentity
from .service import SamsungHealthService
from .state import HealthState, StateStore
from .sync import CacheSynchronizer
from .universal import resolve_manifest

__all__ = ["SamsungHealthClient", "SamsungHealthLocalClient"]


def _publication_read(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._cache.publication_lock():
            return method(self, *args, **kwargs)

    return wrapped


def _sync_locked(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._cache.sync_lock():
            return method(self, *args, **kwargs)

    return wrapped


class SamsungHealthLocalClient:
    """Offline-only facade for inspecting local mirror, running analytics, and resolving schemas."""

    def __init__(self, config: HealthConfig | None = None) -> None:
        self.config = config or HealthConfig()
        self._cache = HealthCache(self.config.cache_path)
        self._catalog_store = self._cache
        self._analysis_engine = HealthAnalysisEngine(self._cache, timezone=self.config.timezone)
        self._analytics = HealthAnalytics(self._cache, timezone=self.config.timezone)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        pass

    @property
    def cache(self) -> HealthCache:
        return self._cache

    @property
    def catalog_store(self) -> HealthCache:
        return self._catalog_store

    @_publication_read
    def doctor(self) -> dict[str, object]:
        return sdk_doctor(self.config, self._cache)

    def types(self, query: str | None = None) -> list[dict[str, object]]:
        return [
            {
                "manifest_id": item.manifest_id,
                "schema_revision": item.schema_revision,
                "manifest_version": item.manifest_version,
            }
            for item in catalog_types(self._catalog_store.load(), query, resolve=True)
        ]

    @_publication_read
    def inventory(self, manifest_id: str | None = None) -> dict[str, object]:
        return inventory(
            self._cache,
            manifest_id,
            manifests=self._catalog_store.load() if manifest_id else None,
        )

    @_publication_read
    def cache_status(self) -> dict[str, object]:
        summary = self._cache.global_inventory()
        sync_states = self._cache.all_sync_status()
        return {
            "records": summary.get("records", 0),
            "manifests_with_records": summary.get("manifests_with_records", 0),
            "encrypted_records": summary.get("encrypted_records", 0),
            "records_with_files": summary.get("records_with_files", 0),
            "records_with_download_urls": summary.get("records_with_download_urls", 0),
            "sync_states_count": len(sync_states),
            "sync_states": sync_states,
        }

    @_publication_read
    def summary(self, day: date | str | None = None) -> dict[str, object]:
        if day is None:
            target_day = datetime.now(tz=self.config.timezone).date()
        elif isinstance(day, str):
            target_day = date.fromisoformat(day)
        else:
            target_day = day
        return self._analytics.summary(target_day)

    @_publication_read
    def analyze(
        self,
        health_type: str,
        *,
        period: str | None = None,
        latest: bool = False,
        since: str | None = None,
        until: str | None = None,
        all_history: bool = False,
        compare: str | None = None,
        group_by: str | None = None,
        field: str | None = None,
        _stats: dict[str, int] | None = None,
    ) -> dict[str, object]:
        if group_by is not None or field is not None:
            return analyze_grouped(
                self._cache,
                self._catalog_store,
                self.config,
                health_type,
                period=period,
                latest=latest,
                since=since,
                until=until,
                all_history=all_history,
                compare=compare,
                group_by=group_by,
                field=field,
                _stats=_stats,
            )
        return analyze_health(
            self._analysis_engine,
            self._catalog_store,
            self.config,
            health_type,
            period=period,
            latest=latest,
            since=since,
            until=until,
            all_history=all_history,
            compare=compare,
        )

    @_publication_read
    def read_data(
        self,
        manifest_id: str,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
        envelope: bool = False,
    ) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 10000:
            raise UsageError("limit must be an integer between 1 and 10000")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise UsageError("offset must be a non-negative integer")

        manifests = self._catalog_store.load()
        resolved = resolve_manifest(manifests, manifest_id)

        tz_str = str(self.config.timezone)
        since_ms = parse_instant_ms(since, timezone=tz_str) if since else None
        until_ms = parse_until_ms(until, timezone=tz_str) if until else None

        if since_ms is not None and until_ms is not None and since_ms > until_ms:
            raise UsageError("since timestamp must not be after until timestamp")

        since_val = since_ms or 0
        until_val = until_ms if until_ms is not None else 9_223_372_036_854_775_807
        return cached_records(
            self._cache,
            resolved.manifest_id,
            since_ms=since_val,
            until_ms=until_val,
            limit=limit,
            offset=offset,
            envelope=envelope,
        )


class SamsungHealthClient(SamsungHealthLocalClient):
    """Online facade supporting authentication, cloud synchronization, and local mirror analytics."""

    def __init__(
        self,
        config: HealthConfig | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(config)
        self._custom_http = http_client is not None
        self._http_client = http_client or httpx.Client(
            timeout=self.config.timeout, follow_redirects=False
        )
        self._store = StateStore(self.config.state_path)
        self._health_auth = HealthAuth(self._http_client)
        self._scsp = ScspIdentity(self._http_client, profile=self.config.device_profile)
        self._service = SamsungHealthService(
            store=self._store,
            master_state_path=self.config.master_state_path,
            health_auth=self._health_auth,
            scsp=self._scsp,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        if not self._custom_http:
            self._http_client.close()

    def initialize_session(self) -> HealthState:
        return self._service.initialize()

    def status(self) -> dict[str, object]:
        return sdk_status(self._store)

    @_sync_locked
    def sync(
        self,
        manifest_id: str | None = None,
        *,
        all_types: bool = False,
        force: bool = False,
    ) -> dict[str, object]:
        if manifest_id and all_types:
            raise UsageError("cannot combine specific manifest_id with all_types=True")
        state = self._service.initialize()
        manifests = self._catalog_store.load()
        if not manifests:
            raise SamsungHealthCloudError("manifest catalog is empty; unable to sync")

        if manifest_id:
            resolved = resolve_manifest(manifests, manifest_id)
            target_manifests = [resolved]
        elif all_types:
            target_manifests = manifests
        else:
            core_ids = {
                "com.samsung.health.sleep",
                "com.samsung.health.sleep_stage",
                "com.samsung.health.heart_rate",
                "com.samsung.health.oxygen_saturation",
                "com.samsung.shealth.step_daily_trend",
                "com.samsung.health.exercise",
                "com.samsung.health.weight",
            }
            target_manifests = [m for m in manifests if m.manifest_id in core_ids] or manifests

        data_client = CloudDataClient(self._http_client, profile=self.config.device_profile)
        syncer = CacheSynchronizer(self._cache, data_client, cloud_authorization=state.cloud_token)
        return syncer.sync(
            target_manifests,
            force=force,
        )

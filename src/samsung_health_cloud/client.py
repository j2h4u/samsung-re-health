from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from functools import wraps
from typing import Concatenate, ParamSpec, Self, TypedDict, TypeVar, Unpack, cast

import httpx

from .account_operations import sdk_doctor, sdk_status
from .analysis_engine import HealthAnalysisEngine
from .analysis_request import analyze_request, daily_analysis
from .analytics import HealthAnalytics
from .cache import HealthCache
from .catalog_application import catalog_types, inventory
from .cloud_operations import SyncSelection, cloud_service, sdk_sync
from .config import HealthConfig
from .local_operations import sync_status
from .local_records import DataSelection, select_data
from .state import HealthState, StateStore

__all__ = ["SamsungHealthClient", "SamsungHealthLocalClient"]

P = ParamSpec("P")
R = TypeVar("R")
Client = TypeVar("Client", bound="SamsungHealthLocalClient")


def _publication_read(
    method: Callable[Concatenate[Client, P], R],
) -> Callable[Concatenate[Client, P], R]:
    @wraps(method)
    def wrapped(self: Client, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._cache.publication_lock():
            return method(self, *args, **kwargs)

    return wrapped


def _sync_locked(
    method: Callable[Concatenate[Client, P], R],
) -> Callable[Concatenate[Client, P], R]:
    @wraps(method)
    def wrapped(self: Client, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._cache.sync_lock():
            return method(self, *args, **kwargs)

    return wrapped


class AnalysisSelection(TypedDict, total=False):
    period: str | None
    latest: bool
    since: str | None
    until: str | None
    all_history: bool
    compare: str | None
    group_by: str | None
    field: str | None
    _stats: dict[str, int] | None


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

    def __exit__(self, _exc_type: object, _exc_val: object, _exc_tb: object) -> None:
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
        return cast(
            dict[str, object],
            inventory(
                self._cache,
                manifest_id,
                manifests=self._catalog_store.load() if manifest_id else None,
            ),
        )

    def cache_status(self) -> dict[str, object]:
        return sync_status(self._cache)

    @_publication_read
    def summary(self, day: date | str | None = None) -> dict[str, object]:
        if day is None:
            target_day = datetime.now(tz=self.config.timezone).date()
        elif isinstance(day, str):
            target_day = date.fromisoformat(day)
        else:
            target_day = day
        return daily_analysis(self._analytics, "summary", target_day)

    @_publication_read
    def analyze(
        self, health_type: str, **selection: Unpack[AnalysisSelection]
    ) -> dict[str, object]:
        unknown = selection.keys() - AnalysisSelection.__annotations__.keys()
        if unknown:
            raise TypeError(f"unexpected keyword argument: {next(iter(unknown))!r}")
        return analyze_request(
            self._cache,
            self._analysis_engine,
            self._catalog_store,
            self.config,
            health_type,
            period=selection.get("period"),
            latest=selection.get("latest", False),
            since=selection.get("since"),
            until=selection.get("until"),
            all_history=selection.get("all_history", False),
            compare=selection.get("compare"),
            group_by=selection.get("group_by"),
            field=selection.get("field"),
            _stats=selection.get("_stats"),
        )

    @_publication_read
    def read_data(
        self, manifest_id: str, **selection: Unpack[DataSelection]
    ) -> list[dict[str, object]]:
        unknown = selection.keys() - DataSelection.__annotations__.keys()
        if unknown:
            raise TypeError(f"unexpected keyword argument: {next(iter(unknown))!r}")
        return select_data(self._cache, self.config, manifest_id, selection)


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
        self._service = cloud_service(
            self._http_client,
            self._store,
            self.config.master_state_path,
            self.config.device_profile,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _exc_type: object, _exc_val: object, _exc_tb: object) -> None:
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
        return cast(
            dict[str, object],
            sdk_sync(
                self._service,
                self._cache,
                self._http_client,
                self.config,
                SyncSelection(manifest_id, all_types, force),
            ),
        )

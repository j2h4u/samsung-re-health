from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from http import HTTPStatus
from typing import TypedDict, Unpack, cast
from urllib.parse import ParseResult, urlparse

import httpx

from .auth import SamsungHealthCloudError, safe_http_call, validate_response_url
from .exceptions import DocumentRequestError, DownloadBudgetExceeded
from .models import DeviceProfile, reject_unknown_options
from .scsp import APP_VERSION

__all__ = ["DATA_URL", "CloudDataClient"]

DATA_URL = "https://api.samsungcloud.com"
_MANIFEST_PATTERN = re.compile(r"com\.samsung\.(?:health|shealth)(?:\.[a-z0-9_]+)+")
_E2EE_HEADERS = {"enabled": "ON", "disabled": "OFF", "none": "NONE"}
_ALLOWED_DATA_HOSTS = {"api.samsungcloud.com"}
_HTTPS_PORT = 443
_MAX_PAGE_SIZE = 1000


def _validate_authority(parsed: ParseResult) -> str:
    if parsed.scheme != "https":
        raise SamsungHealthCloudError("data transport must use HTTPS")
    if not parsed.hostname:
        raise SamsungHealthCloudError("data transport URL missing hostname")
    if parsed.username or parsed.password:
        raise SamsungHealthCloudError("data transport userinfo forbidden")
    if parsed.port is not None and parsed.port != _HTTPS_PORT:
        raise SamsungHealthCloudError("data transport non-443 port forbidden")
    return parsed.hostname.lower()


def _validate_host(hostname: str) -> None:
    if hostname not in _ALLOWED_DATA_HOSTS:
        raise SamsungHealthCloudError(f"untrusted host for health data transport: '{hostname}'")


def _validate_data_base_url(url: str) -> str:
    parsed = urlparse(url)
    hostname = _validate_authority(parsed)
    if parsed.path not in ("", "/"):
        raise SamsungHealthCloudError("data transport base URL path must be root")
    if parsed.query or parsed.fragment:
        raise SamsungHealthCloudError("data transport query/fragment forbidden")
    _validate_host(hostname)
    return f"https://{hostname}"


def _validate_endpoint_url(url: str) -> str:
    parsed = urlparse(url)
    hostname = _validate_authority(parsed)
    if not parsed.path.startswith("/data/v3/"):
        raise SamsungHealthCloudError("data transport endpoint path must begin with /data/v3/")
    if parsed.query or parsed.fragment:
        raise SamsungHealthCloudError("data transport query/fragment forbidden in base endpoint")
    _validate_host(hostname)
    return url


def _validate_time_range(start_time: int | None, end_time: int | None) -> None:
    if (start_time is not None and start_time < 0) or (end_time is not None and end_time < 0):
        raise ValueError("time bounds must be non-negative")
    if start_time is not None and end_time is not None and start_time > end_time:
        raise ValueError("start time must not be after end time")


def _event_params(checkpoint: int, limit: int) -> dict[str, str]:
    if not isinstance(checkpoint, int) or isinstance(checkpoint, bool) or checkpoint < 0:
        raise ValueError("checkpoint must be a non-negative integer")
    return {"limit": str(limit), "lastCheckPoint": str(checkpoint)}


@dataclass(frozen=True, slots=True)
class _DataQuery:
    limit: int = 1
    page_token: str | None = None
    e2ee_state: str = "disabled"
    start_time: int | None = None
    end_time: int | None = None
    checkpoint: int | None = None


def _data_request(
    *,
    manifest_id: str,
    schema_revision: int,
    query: _DataQuery,
) -> tuple[str, dict[str, str]]:
    limit, page_token, e2ee_state = query.limit, query.page_token, query.e2ee_state
    start_time, end_time, checkpoint = query.start_time, query.end_time, query.checkpoint
    if not _MANIFEST_PATTERN.fullmatch(manifest_id):
        raise ValueError("invalid Samsung Health manifest id")
    if not 1 <= limit <= _MAX_PAGE_SIZE:
        raise ValueError("limit must be between 1 and 1000")
    if schema_revision < 0:
        raise ValueError("schema revision must be non-negative")
    if e2ee_state not in _E2EE_HEADERS:
        raise ValueError("invalid E2EE state")
    _validate_time_range(start_time, end_time)
    params: dict[str, str] = {
        "schemaRevision": str(schema_revision),
        "limit": str(limit),
    }
    if page_token:
        params["pageToken"] = page_token
    if start_time is not None:
        params["start_time"] = str(start_time)
    if end_time is not None:
        params["end_time"] = str(end_time)

    if checkpoint is not None:
        params = _event_params(checkpoint, limit)
    endpoint = "events" if checkpoint is not None else "documents"
    return endpoint, params


class _DocumentOptions(TypedDict, total=False):
    limit: int
    page_token: str | None
    e2ee_state: str
    start_time: int | None
    end_time: int | None


class PageOptions(TypedDict, total=False):
    limit: int
    e2ee_state: str
    start_page_token: str | None
    start_time: int | None
    end_time: int | None


class _IteratorOptions(TypedDict, total=False):
    page_size: int
    e2ee_state: str
    start_time: int | None
    end_time: int | None


class CloudDataClient:
    """Strictly GET-only client for fetching documents from Samsung Cloud data endpoints."""

    def __init__(
        self,
        client: httpx.Client,
        *,
        base_url: str = DATA_URL,
        profile: DeviceProfile | None = None,
        download_budget_bytes: int | None = None,
    ) -> None:
        self.client = client
        self.base_url = _validate_data_base_url(base_url)
        self.profile = profile or DeviceProfile()
        self.download_budget_bytes = download_budget_bytes
        self.downloaded_bytes = 0

    def _get_documents(
        self, url: str, *, params: dict[str, str], headers: dict[str, str]
    ) -> httpx.Response:
        if self.download_budget_bytes is None:
            response = self.client.get(url, params=params, headers=headers, follow_redirects=False)
            self.downloaded_bytes += response.num_bytes_downloaded
            return response

        if self.downloaded_bytes >= self.download_budget_bytes:
            raise DownloadBudgetExceeded("document download budget exhausted")
        with self.client.stream(
            "GET", url, params=params, headers=headers, follow_redirects=False
        ) as response:
            body = bytearray()
            for chunk in response.iter_raw():
                self.downloaded_bytes += len(chunk)
                if self.downloaded_bytes > self.download_budget_bytes:
                    raise DownloadBudgetExceeded("document download budget exhausted")
                body.extend(chunk)
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                content=bytes(body),
                request=response.request,
            )

    def _list_data(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        query: _DataQuery,
    ) -> dict[str, object]:
        endpoint, params = _data_request(
            manifest_id=manifest_id,
            schema_revision=schema_revision,
            query=query,
        )
        target_url = f"{self.base_url}/data/v3/{manifest_id}/{endpoint}"
        _validate_endpoint_url(target_url)

        response = safe_http_call(
            "document GET",
            lambda: self._get_documents(
                target_url,
                params=params,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": f"{self.profile.model_name}; {self.profile.client_tag}; com.sec.android.app.shealth={APP_VERSION}",
                    "authorization": cloud_authorization,
                    "x-sc-e2ee-state": _E2EE_HEADERS[query.e2ee_state],
                },
            ),
        )
        parsed_base = urlparse(self.base_url)
        expected_host = (parsed_base.hostname or "api.samsungcloud.com").lower()
        validate_response_url(
            response,
            expected_host=expected_host,
            expected_path=f"/data/v3/{manifest_id}/{endpoint}",
            operation="document GET",
            expected_query=str(httpx.QueryParams(params)),
        )
        if getattr(response, "history", None) or response.is_redirect:
            raise SamsungHealthCloudError("document GET redirect not allowed")
        if response.status_code != HTTPStatus.OK:
            raise DocumentRequestError(response.status_code)
        try:
            payload = cast(object, response.json())
        except ValueError as exc:
            raise SamsungHealthCloudError("document GET returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise SamsungHealthCloudError("document GET returned an invalid payload")
        return cast(dict[str, object], payload)

    # Public data client exposes Samsung document query parameters.
    def list_documents(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        **options: Unpack[_DocumentOptions],
    ) -> dict[str, object]:
        return self._list_data(
            manifest_id=manifest_id,
            schema_revision=schema_revision,
            cloud_authorization=cloud_authorization,
            query=_DataQuery(**options),
        )

    def list_events(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        checkpoint: int,
        limit: int = 1000,
    ) -> dict[str, object]:
        return self._list_data(
            manifest_id=manifest_id,
            schema_revision=schema_revision,
            cloud_authorization=cloud_authorization,
            query=_DataQuery(limit=limit, checkpoint=checkpoint),
        )

    # Public pagination exposes Samsung document query parameters.
    def iter_pages(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        **options: Unpack[PageOptions],
    ) -> Iterator[dict[str, object]]:
        reject_unknown_options(options.keys(), PageOptions.__annotations__.keys())
        page_token: str | None = options.get("start_page_token")
        seen_tokens: set[str] = set()
        if page_token:
            seen_tokens.add(page_token)
        first = True
        while page_token or first:
            first = False
            page = self.list_documents(
                manifest_id=manifest_id,
                schema_revision=schema_revision,
                cloud_authorization=cloud_authorization,
                limit=options.get("limit", 1000),
                page_token=page_token,
                e2ee_state=options.get("e2ee_state", "disabled"),
                start_time=options.get("start_time"),
                end_time=options.get("end_time"),
            )
            next_token = page.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token:
                yield page
                break
            if next_token == page_token or next_token in seen_tokens:
                raise SamsungHealthCloudError(f"pagination loop: {manifest_id}")
            seen_tokens.add(next_token)
            yield page
            page_token = next_token

    # Public document iterator exposes Samsung query parameters.
    def iter_documents(
        self,
        *,
        manifest_id: str,
        schema_revision: int,
        cloud_authorization: str,
        **options: Unpack[_IteratorOptions],
    ) -> Iterator[dict[str, object]]:
        reject_unknown_options(options.keys(), _IteratorOptions.__annotations__.keys())
        for page in self.iter_pages(
            manifest_id=manifest_id,
            schema_revision=schema_revision,
            cloud_authorization=cloud_authorization,
            limit=options.get("page_size", 1000),
            e2ee_state=options.get("e2ee_state", "disabled"),
            start_time=options.get("start_time"),
            end_time=options.get("end_time"),
        ):
            documents = page.get("documents", [])
            if isinstance(documents, list):
                for doc in cast(list[object], documents):
                    if isinstance(doc, dict):
                        yield cast(dict[str, object], doc)

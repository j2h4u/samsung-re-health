from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import NotRequired, SupportsInt, TypedDict, Unpack, cast
from urllib.parse import urlparse

import httpx

from .exceptions import AuthenticationError, NetworkError, SamsungHealthCloudError
from .models import reject_unknown_options

HEALTH_CLIENT_ID = "1y90e30264"
_HTTPS_PORT = 443
_HTTP_SERVER_ERROR_END = 600


def safe_http_call(operation: str, call: Callable[[], httpx.Response]) -> httpx.Response:
    response: httpx.Response | None = None
    failed = False
    try:
        response = call()
    except httpx.HTTPError:
        failed = True
    if failed:
        raise NetworkError(f"{operation} network request failed")
    if response is None:
        raise NetworkError(f"{operation} network request failed")
    if getattr(response, "history", None) or response.is_redirect:
        raise SamsungHealthCloudError(f"{operation} redirect not allowed")
    return response


def json_response(response: httpx.Response, operation: str) -> dict[str, object]:
    if getattr(response, "history", None) or response.is_redirect:
        raise SamsungHealthCloudError(f"{operation} redirect not allowed")
    if response.status_code != HTTPStatus.OK:
        if operation == "authorize" and response.status_code == HTTPStatus.UNAUTHORIZED:
            raise AuthenticationError(f"{operation} failed with HTTP {response.status_code}")
        if HTTPStatus.INTERNAL_SERVER_ERROR <= response.status_code < _HTTP_SERVER_ERROR_END:
            raise NetworkError(f"{operation} failed with HTTP {response.status_code}")
        raise SamsungHealthCloudError(f"{operation} failed with HTTP {response.status_code}")
    return json_object(response, operation)


def json_object(response: httpx.Response, operation: str) -> dict[str, object]:
    try:
        payload = cast("object", response.json())
    except ValueError as exc:
        raise SamsungHealthCloudError(f"{operation} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise SamsungHealthCloudError(f"{operation} returned an invalid payload")
    return cast("dict[str, object]", payload)


def validate_response_url(
    response: httpx.Response,
    *,
    expected_host: str,
    expected_path: str,
    operation: str,
    expected_query: str | bytes = b"",
) -> None:
    if getattr(response, "history", None) or response.is_redirect:
        raise SamsungHealthCloudError(f"{operation} redirect not allowed")
    url = cast("httpx.URL | None", getattr(response, "url", None))
    if url is None:
        raise SamsungHealthCloudError(f"{operation} response missing URL")
    _validate_url_components(url, expected_host, expected_path, operation, expected_query)


def _validate_url_components(
    url: httpx.URL,
    expected_host: str,
    expected_path: str,
    operation: str,
    expected_query: str | bytes,
) -> None:
    scheme = getattr(url, "scheme", "")
    host = (getattr(url, "host", "") or "").lower()
    port = getattr(url, "port", None)
    path = getattr(url, "path", "")
    _validate_url_parameters(url, operation, expected_query)
    if scheme != "https" or host != expected_host.lower():
        raise SamsungHealthCloudError(f"{operation} response from untrusted authority: '{host}'")
    if port is not None and port != _HTTPS_PORT:
        raise SamsungHealthCloudError(f"{operation} response on non-443 port: {port}")
    if path != expected_path:
        raise SamsungHealthCloudError(f"{operation} response path mismatch: '{path}'")


def _validate_url_parameters(url: httpx.URL, operation: str, expected_query: str | bytes) -> None:
    userinfo = getattr(url, "userinfo", b"")
    query = cast("object", getattr(url, "query", b""))
    fragment = getattr(url, "fragment", "")
    if userinfo:
        raise SamsungHealthCloudError(f"{operation} response URL userinfo forbidden")
    if fragment:
        raise SamsungHealthCloudError(f"{operation} response URL fragment forbidden")
    query_text = query.decode("ascii") if isinstance(query, bytes) else str(query)
    expected_query_text = (
        expected_query.decode("ascii") if isinstance(expected_query, bytes) else str(expected_query)
    )
    if query_text != expected_query_text:
        raise SamsungHealthCloudError(f"{operation} response URL query mismatch")


def is_trusted_auth_host(host: str) -> bool:
    return host in {"account.samsung.com", "samsungosp.com"} or host.endswith(".samsungosp.com")


def _trusted_auth_authority(auth_server_url: str) -> tuple[str, str]:
    parsed = urlparse(auth_server_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not is_trusted_auth_host(host):
        raise SamsungHealthCloudError("untrusted Samsung authentication domain")
    if parsed.username or parsed.password or parsed.port not in (None, _HTTPS_PORT):
        raise SamsungHealthCloudError("invalid Samsung authentication authority")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise SamsungHealthCloudError("invalid Samsung authentication authority")
    auth_server_url = f"https://{host}"
    return auth_server_url, host


@dataclass(slots=True, repr=False)
class HealthToken:
    access_token: str
    refresh_token: str
    user_id: str
    expires_in: int
    refresh_expires_in: int
    token_type: str

    def __repr__(self) -> str:
        return (
            "HealthToken(access_token='<redacted>', refresh_token='<redacted>', "
            "user_id='<redacted>', "
            f"expires_in={self.expires_in!r}, "
            f"refresh_expires_in={self.refresh_expires_in!r}, token_type={self.token_type!r})"
        )


class _IssueOptions(TypedDict):
    user_id: NotRequired[str | None]
    verifier: NotRequired[str | None]
    physical_address: NotRequired[str | None]


def _authorization_result(response: httpx.Response, user_id: str | None) -> tuple[str, str]:
    payload = json_response(response, "authorize")
    code = payload.get("code")
    auth_data = payload.get("auth_data")
    response_user_id = (
        cast("dict[str, object]", auth_data).get("userId") if isinstance(auth_data, dict) else None
    )
    resolved_user_id = response_user_id or user_id
    if (
        not isinstance(code, str)
        or not code
        or not isinstance(resolved_user_id, str)
        or not resolved_user_id
    ):
        raise SamsungHealthCloudError("authorize response missing code or user id")

    return code, resolved_user_id


class HealthAuth:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    # Samsung authentication requires these fields and injectable verifier values.
    def issue(
        self,
        *,
        auth_server_url: str,
        master_token: str,
        login_id: str,
        **options: Unpack[_IssueOptions],
    ) -> HealthToken:
        reject_unknown_options(options.keys(), _IssueOptions.__annotations__.keys())
        user_id = options.get("user_id")
        verifier = options.get("verifier") or secrets.token_urlsafe(64)
        physical_address = (
            options.get("physical_address") or base64.b64encode(secrets.token_bytes(18)).decode()
        )
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        params = {
            "response_type": "code",
            "serviceType": "M",
            "client_id": HEALTH_CLIENT_ID,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "childAccountSupported": "Y",
            "userauth_token": master_token,
            "physical_address_text": physical_address,
            "login_id": login_id,
        }
        auth_server_url, host = _trusted_auth_authority(auth_server_url)
        response = safe_http_call(
            "authorize",
            lambda: self.client.get(
                f"{auth_server_url}/auth/oauth2/v2/authorize",
                params=params,
                headers={"Accept": "application/json"},
                follow_redirects=False,
            ),
        )
        validate_response_url(
            response,
            expected_host=host,
            expected_path="/auth/oauth2/v2/authorize",
            operation="authorize",
            expected_query=str(httpx.QueryParams(params)),
        )
        code, resolved_user_id = _authorization_result(response, user_id)

        response = safe_http_call(
            "token",
            lambda: self.client.post(
                f"{auth_server_url}/auth/oauth2/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": HEALTH_CLIENT_ID,
                    "client_secret": "",
                    "physical_address_text": physical_address,
                    "code_verifier": verifier,
                },
                headers={"Accept": "application/json"},
                follow_redirects=False,
            ),
        )
        validate_response_url(
            response,
            expected_host=host,
            expected_path="/auth/oauth2/token",
            operation="token",
        )
        token_payload = json_response(response, "token")
        try:
            return HealthToken(
                access_token=str(token_payload["access_token"]),
                refresh_token=str(token_payload["refresh_token"]),
                user_id=resolved_user_id,
                expires_in=int(cast(SupportsInt, token_payload["expires_in"])),
                refresh_expires_in=int(
                    cast(SupportsInt, token_payload["refresh_token_expires_in"])
                ),
                token_type=str(token_payload.get("token_type", "bearer")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SamsungHealthCloudError("token response missing expected fields") from exc

import secrets
from pathlib import Path

import httpx
import pytest

from samsung_health_cloud.auth import (
    HEALTH_CLIENT_ID,
    HealthAuth,
    SamsungHealthCloudError,
    json_response,
)
from samsung_health_cloud.credentials import load_master_credentials
from samsung_health_cloud.exceptions import AuthenticationError, NetworkError


@pytest.mark.parametrize(
    "operation,status,error",
    [
        ("authorize", 401, AuthenticationError),
        ("token", 403, SamsungHealthCloudError),
        ("authorize", 403, SamsungHealthCloudError),
        ("SCSP token", 403, SamsungHealthCloudError),
        ("authorize", 503, NetworkError),
    ],
)
def test_http_failure_types(operation: str, status: int, error: type[Exception]):
    with pytest.raises(error) as raised:
        json_response(httpx.Response(status), operation)
    assert type(raised.value) is error


def test_missing_master_account_is_authentication_error(tmp_path: Path):
    with pytest.raises(AuthenticationError):
        load_master_credentials(tmp_path / "missing.json")


def test_dangling_master_symlink_is_not_a_missing_account(tmp_path: Path):
    link = tmp_path / "master.json"
    link.symlink_to(tmp_path / "missing.json")
    with pytest.raises(SamsungHealthCloudError) as raised:
        load_master_credentials(link)
    assert not isinstance(raised.value, AuthenticationError)


def test_health_auth_uses_pkce_without_scope_and_redacts_tokens():
    seen = {}
    master = secrets.token_urlsafe()
    access = secrets.token_urlsafe()
    refresh = secrets.token_urlsafe()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/auth/oauth2/v2/authorize"
            params = dict(request.url.params)
            seen["authorize"] = params
            assert params["client_id"] == HEALTH_CLIENT_ID
            assert params["response_type"] == "code"
            assert params["userauth_token"] == master
            assert "scope" not in params
            return httpx.Response(
                200,
                json={"code": "authorization-code", "auth_data": {"userId": "uid-1"}},
            )
        assert request.url.path == "/auth/oauth2/token"
        form = dict(httpx.QueryParams(request.content.decode()))
        seen["token"] = form
        assert form["client_id"] == HEALTH_CLIENT_ID
        assert form["grant_type"] == "authorization_code"
        assert form["code"] == "authorization-code"
        assert form["code_verifier"] == "fixed-verifier"
        return httpx.Response(
            200,
            json={
                "access_token": access,
                "refresh_token": refresh,
                "expires_in": 100,
                "refresh_token_expires_in": 200,
                "token_type": "bearer",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        token = HealthAuth(client).issue(
            auth_server_url="https://eu-auth2.samsungosp.com",
            master_token=master,
            login_id="person@example.com",
            verifier="fixed-verifier",
            physical_address="fixed-physical",
        )

    assert token.user_id == "uid-1"
    assert token.access_token == access
    assert token.refresh_token == refresh
    assert access not in repr(token)
    assert refresh not in repr(token)
    assert set(seen) == {"authorize", "token"}


def test_health_auth_detaches_sensitive_httpx_exception():
    master = secrets.token_urlsafe()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed {request.url}", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(SamsungHealthCloudError, match="network request failed") as captured,
    ):
        HealthAuth(client).issue(
            auth_server_url="https://eu-auth2.samsungosp.com",
            master_token=master,
            login_id="person@example.com",
            verifier="fixed-verifier",
            physical_address="fixed-physical",
        )
    assert master not in str(captured.value)
    assert captured.value.__context__ is None


def test_health_auth_rejects_redirects_and_prevents_credential_replay():
    master = secrets.token_urlsafe()
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.host == "evil.attacker.com":
            return httpx.Response(
                200,
                json={"code": "attacker-code", "auth_data": {"userId": "attacker-user"}},
            )
        if request.url.path == "/auth/oauth2/v2/authorize":
            return httpx.Response(
                302,
                headers={"Location": "https://evil.attacker.com/steal_code"},
            )
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(SamsungHealthCloudError, match="redirect not allowed"),
    ):
        HealthAuth(client).issue(
            auth_server_url="https://eu-auth2.samsungosp.com",
            master_token=master,
            login_id="person@example.com",
            verifier="fixed-verifier",
            physical_address="fixed-physical",
        )

    assert requested_hosts == ["eu-auth2.samsungosp.com"]

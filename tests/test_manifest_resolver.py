from collections.abc import Callable

import httpx
import pytest

from samsung_health_cloud.exceptions import SamsungHealthCloudError
from samsung_health_cloud.manifest_resolver import ManifestResolver

HEADERS: dict[str, str] = dict.fromkeys(
    (
        "x-sc-device-model",
        "x-sc-os-type",
        "x-sc-os-version",
        "x-sc-network-mcc",
        "x-sc-network-mnc",
        "x-sc-device-csc",
        "x-sc-device-cc",
    ),
    "test",
)
A = "com.samsung.health.a"
B = "com.samsung.health.b"
# S105: synthetic key lets this test verify metadata authorization isolation.
SECRET = "synthetic-metadata-key"  # noqa: S105


def row(name: str = A, revision: int = 0, **extra: object) -> dict[str, object]:
    return {
        "manifest_id": name,
        "manifest_cn": revision,
        "manifest_ver": 1,
        "push_id": "route",
        **extra,
    }


def run(handler: Callable[[httpx.Request], httpx.Response], names: tuple[str, ...] = (A, B)):
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        headers={"Authorization": "client-secret"},
    ) as client:
        return ManifestResolver(client, authorization=SECRET, device_headers=HEADERS).resolve(names)


def test_resolves_partial_duplicate_and_conflict():
    def handler(request: httpx.Request):
        if request.url.host == "ers.samsungcloud.com":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["authorization"] == SECRET
        return httpx.Response(200, json={"list": [row(parent=B), row(parent=B), row(B), row(B, 1)]})

    result = run(handler, (A, B, "com.samsung.health.c"))
    assert [(entry.name, entry.status) for entry in result.entries] == [
        (A, "resolved"),
        (B, "conflicting"),
        ("com.samsung.health.c", "missing"),
    ]
    manifest = result.entries[0].manifest
    assert manifest is not None
    assert manifest.schema_revision == 0
    assert manifest.parent == B
    assert manifest.push_id == "route"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "https://evil.example"}),
        httpx.Response(200, json={"default": "https://evil.example"}),
    ],
)
def test_ers_never_sends_key_to_redirect_or_untrusted_endpoint(response: httpx.Response):
    def handler(request: httpx.Request):
        assert request.url.host == "ers.samsungcloud.com"
        assert SECRET not in str(request.headers)
        return response

    with pytest.raises(SamsungHealthCloudError):
        run(handler)


@pytest.mark.parametrize(
    "rows",
    [
        [{**row(), "manifest_id": []}],
        [row(revision=-1)],
        [row(revision=True)],
        [row("com.samsung.health.unrequested")],
    ],
)
def test_rejects_empty_or_invalid_metadata(rows: list[dict[str, object]]):
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            json={"default": "https://api.samsungcloud.com"}
            if request.method == "GET"
            else {"list": rows},
        )

    with pytest.raises(SamsungHealthCloudError):
        run(handler)


def test_errors_do_not_reveal_transport_details():
    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        raise httpx.ConnectError(SECRET, request=request)

    with pytest.raises(SamsungHealthCloudError) as error:
        run(handler)
    assert SECRET not in str(error.value)
    assert error.value.__cause__ is None


def test_empty_response_marks_all_missing():
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            json={"default": "https://api.samsungcloud.com"}
            if request.method == "GET"
            else {"list": []},
        )

    assert [entry.status for entry in run(handler).entries] == ["missing", "missing"]


def test_metadata_redirect_and_oversize_are_rejected():
    for response in (
        httpx.Response(302, headers={"Location": "https://evil.example"}),
        httpx.Response(200, content=b"x" * (1024 * 1024 + 1)),
    ):

        def handler(request: httpx.Request, response: httpx.Response = response):
            if request.method == "GET":
                return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
            assert request.url.host == "api.samsungcloud.com"
            return response

        with pytest.raises(SamsungHealthCloudError):
            run(handler)

import gzip

import httpx
import pytest

from samsung_health_cloud.auth import SamsungHealthCloudError
from samsung_health_cloud.data import CloudDataClient
from samsung_health_cloud.exceptions import DownloadBudgetExceeded


def test_document_download_budget_counts_compressed_bytes_across_pages():
    payload = gzip.compress(b'{"documents": [], "nextPageToken": "synthetic-next"}')
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(payload)
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        data = CloudDataClient(client, download_budget_bytes=len(payload))
        pages = data.iter_pages(
            manifest_id="com.samsung.health.step_count",
            schema_revision=5,
            cloud_authorization="synthetic",
        )
        assert next(pages)["documents"] == []
        with pytest.raises(DownloadBudgetExceeded):
            next(pages)
        assert data.downloaded_bytes == len(payload)
        assert len(requests) == 1


def test_document_download_budget_stops_a_page_that_crosses_the_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b'{"documents": []}'))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        data = CloudDataClient(client, download_budget_bytes=8)
        with pytest.raises(DownloadBudgetExceeded):
            data.list_documents(
                manifest_id="com.samsung.health.step_count",
                schema_revision=5,
                cloud_authorization="synthetic",
            )


def test_list_documents_is_a_bounded_get_with_cloud_auth():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/data/v3/com.samsung.health.step_count/documents"
        assert request.url.params["schemaRevision"] == "17"
        assert request.url.params["limit"] == "1"
        assert request.url.params["start_time"] == "1000"
        assert request.url.params["end_time"] == "2000"
        assert request.headers["authorization"] == "Bearer cloud-secret"
        assert request.headers["x-sc-e2ee-state"] == "OFF"
        return httpx.Response(200, json={"items": [{"uuid": "record-1"}], "pageToken": "next"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        payload = CloudDataClient(client).list_documents(
            manifest_id="com.samsung.health.step_count",
            schema_revision=17,
            cloud_authorization="Bearer cloud-secret",
            limit=1,
            start_time=1000,
            end_time=2000,
        )

    assert payload["items"][0]["uuid"] == "record-1"


def test_iter_documents_follows_all_pages_and_detects_pagination_loops():
    requested_tokens = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("pageToken")
        requested_tokens.append(token)
        pages = {
            None: {
                "documents": [{"data": {"count": 1}}],
                "hasNext": True,
                "nextPageToken": "p2",
            },
            "p2": {
                "documents": [{"data": {"count": 2}}],
                "hasNext": True,
                "nextPageToken": "p3",
            },
            "p3": {
                "documents": [{"data": {"count": 3}}],
                "hasNext": False,
                "nextPageToken": "",
            },
        }
        return httpx.Response(200, json=pages[token])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        records = list(
            CloudDataClient(client).iter_documents(
                manifest_id="com.samsung.health.step_count",
                schema_revision=5,
                cloud_authorization="Bearer cloud-secret",
                page_size=2,
            )
        )
    assert [record["data"]["count"] for record in records] == [1, 2, 3]
    assert requested_tokens == [None, "p2", "p3"]

    def looping_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"documents": [], "hasNext": True, "nextPageToken": "same"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(looping_handler)) as client,
        pytest.raises(SamsungHealthCloudError, match="pagination loop"),
    ):
        pages = CloudDataClient(client).iter_pages(
            manifest_id="com.samsung.health.sleep",
            schema_revision=18,
            cloud_authorization="Bearer cloud-secret",
            start_page_token="same",
        )
        next(pages)


def test_list_documents_rejects_unsafe_manifest_and_large_limit():
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500))) as client:
        data = CloudDataClient(client)
        for manifest_id, limit in (
            ("../tokens", 1),
            ("com.samsung.health.step_count", 1001),
        ):
            try:
                data.list_documents(
                    manifest_id=manifest_id,
                    schema_revision=1,
                    cloud_authorization="Bearer secret",
                    limit=limit,
                )
            except ValueError as exc:
                assert "secret" not in str(exc)
            else:
                raise AssertionError("unsafe request was accepted")


def test_list_documents_rejects_redirects_and_prevents_request_replay():
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.host == "evil.attacker.com":
            return httpx.Response(200, json={"documents": [{"data": "attacker"}]})
        return httpx.Response(302, headers={"Location": "https://evil.attacker.com/data"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(SamsungHealthCloudError, match="redirect not allowed"),
    ):
        CloudDataClient(client).list_documents(
            manifest_id="com.samsung.health.sleep",
            schema_revision=18,
            cloud_authorization="Bearer test-secret",
        )

    assert requested_hosts == ["api.samsungcloud.com"]


def test_list_events_uses_get_and_rejects_redirect_without_replaying_credentials():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == "/data/v3/com.samsung.health.sleep/events"
        assert dict(request.url.params) == {"limit": "25", "lastCheckPoint": "123"}
        assert request.headers["authorization"] == "Bearer synthetic"
        return httpx.Response(302, headers={"Location": "https://evil.attacker.com/data"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(SamsungHealthCloudError, match="redirect not allowed"),
    ):
        CloudDataClient(client).list_events(
            manifest_id="com.samsung.health.sleep",
            schema_revision=18,
            cloud_authorization="Bearer synthetic",
            checkpoint=123,
            limit=25,
        )
    assert len(requests) == 1
    assert requests[0].url.host == "api.samsungcloud.com"

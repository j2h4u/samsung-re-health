from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from samsung_health_cloud.auth import HealthAuth
from samsung_health_cloud.data import CloudDataClient
from samsung_health_cloud.exporter import JsonlExporter


def _forbid_request(_request: httpx.Request) -> httpx.Response:
    pytest.fail("An invalid option must be rejected before sending a request")


def _assert_rejects_unknown_option(call: Callable[..., object], **known: object) -> None:
    with pytest.raises(TypeError, match=r"unexpected keyword argument.*typo"):
        result = call(**known, typo=True)
        if isinstance(result, Iterator):
            next(result)


def test_unknown_named_options_are_rejected(tmp_path: Path) -> None:
    with httpx.Client(transport=httpx.MockTransport(_forbid_request)) as client:
        token = str(tmp_path)
        auth = HealthAuth(client)
        data = CloudDataClient(client)
        common = {
            "manifest_id": "com.samsung.health.steps",
            "schema_revision": 1,
            "cloud_authorization": "token",
        }
        _assert_rejects_unknown_option(
            auth.issue,
            auth_server_url="https://account.samsung.com",
            master_token=token,
            login_id="user",
        )
        for method in (data.list_documents, data.iter_pages, data.iter_documents):
            _assert_rejects_unknown_option(method, **common)
        _assert_rejects_unknown_option(
            JsonlExporter().export_manifest,
            data_client=Mock(),
            manifest=Mock(),
            cloud_authorization="token",
            output_path=tmp_path / "export",
        )

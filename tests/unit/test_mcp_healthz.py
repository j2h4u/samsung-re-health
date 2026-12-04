from datetime import UTC, datetime, timedelta
from typing import cast

import anyio
import httpx
import pytest

from samsung_health_cloud import mcp_backend


@pytest.mark.parametrize(
    ("probes", "worker", "expected", "reason"),
    [
        ([True, True], {}, 200, None),
        ([False], {}, 503, "cli_unavailable"),
        ([True, False], {}, 503, "mcp_unavailable"),
        ([True, True], OSError("private secret"), 503, "worker_unavailable"),
    ],
)
def test_healthz_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    probes: list[bool],
    worker: dict[str, object] | Exception,
    expected: int,
    reason: str | None,
) -> None:
    monkeypatch.setenv("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET", "/private/worker")
    monkeypatch.setattr(mcp_backend, "_probe", lambda *_args, **_kwargs: probes.pop(0))

    def worker_request(*_args: object) -> dict[str, object]:
        if isinstance(worker, Exception):
            raise worker
        return worker

    monkeypatch.setattr(mcp_backend, "sync_request", worker_request)

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_backend.app), base_url="http://test"
        ) as client:
            return await client.get("/healthz")

    response = anyio.run(exercise)
    assert response.status_code == expected
    assert cast(dict[str, object], response.json()).get("reason") == reason
    assert "private" not in response.text


def test_healthz_only_rejects_sustained_connection_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    status = {
        "connection_failure_reason": "login_required",
        "connection_failure_since": (now - timedelta(minutes=20)).isoformat(),
        "connection_failure_last_at": now.isoformat(),
        "connection_failure_count": 2,
        "latest": {
            "outcome": "error",
            "failure_reason": "login_required",
            "finished_at": now.isoformat(),
        },
    }
    monkeypatch.setenv("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET", "/worker")
    monkeypatch.setattr(mcp_backend, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(mcp_backend, "sync_request", lambda *_args: status)
    assert mcp_backend._health_reason() == "login_required"
    status["connection_failure_count"] = 1
    assert mcp_backend._health_reason() is None

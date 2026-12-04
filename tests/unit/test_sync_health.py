from datetime import UTC, datetime, timedelta

import pytest

from samsung_health_cloud.sync_control import connection_status


@pytest.mark.parametrize(
    ("status", "configured", "expected"),
    [
        (None, False, "not_configured"),
        (None, True, "worker_unavailable"),
        ({}, True, "pending"),
        ({"latest": {"outcome": "partial"}}, True, "partial"),
        ({"latest": {"outcome": "budget_exhausted"}}, True, "partial"),
        (
            {"latest": {"outcome": "error", "failure_reason": "login_required"}},
            True,
            "login_required",
        ),
        (
            {"latest": {"outcome": "error", "failure_reason": "cloud_unreachable"}},
            True,
            "cloud_unreachable",
        ),
        ({"latest": {"outcome": "error", "failure_reason": "private secret"}}, True, "sync_failed"),
    ],
)
def test_connection_status(
    status: dict[str, object] | None, configured: bool, expected: str
) -> None:
    result = connection_status(status, configured=configured)
    assert result["status"] == expected
    assert "private secret" not in str(result)


def test_success_and_stale() -> None:
    now = datetime.now(UTC)
    assert (
        connection_status({"last_success": now.isoformat()}, configured=True)["status"] == "healthy"
    )
    result = connection_status(
        {"last_success": (now - timedelta(minutes=61)).isoformat()}, configured=True
    )
    assert result["status"] == "stale"
    assert result["last_success"] is not None
    assert connection_status({"last_success": "secret"}, configured=True)["last_success"] is None


@pytest.mark.parametrize(
    ("reason", "count", "minutes", "expected"),
    [
        ("login_required", 2, 15, True),
        ("cloud_unreachable", 2, 15, True),
        ("login_required", 2, 14, False),
        ("login_required", 1, 20, False),
        ("login_required", True, 20, False),
        ("sync_failed", 2, 20, False),
    ],
)
def test_persistent_failure(reason: str, count: int, minutes: int, expected: bool) -> None:
    since = datetime.now(UTC) - timedelta(minutes=20)
    finished = (since + timedelta(minutes=minutes)).isoformat()
    status = {
        "connection_failure_reason": reason,
        "connection_failure_since": since.isoformat(),
        "connection_failure_last_at": finished,
        "connection_failure_count": count,
        "latest": {
            "outcome": "error",
            "failure_reason": reason,
            "finished_at": finished,
        },
    }
    result = connection_status(status, configured=True)
    assert result["persistent_failure"] is expected
    assert result["last_attempt"] == finished


def test_inconclusive_latest_outcome_keeps_the_confirmed_streak() -> None:
    now = datetime.now(UTC)
    since = now - timedelta(hours=1)
    status = {
        "connection_failure_reason": "login_required",
        "connection_failure_since": since.isoformat(),
        "connection_failure_last_at": (now - timedelta(minutes=30)).isoformat(),
        "connection_failure_count": 2,
        "latest": {
            "outcome": "timeout",
            "failure_reason": "sync_failed",
            "finished_at": now.isoformat(),
        },
    }
    result = connection_status(status, configured=True)
    assert result["status"] == "sync_failed"
    assert result["connection_failure_reason"] == "login_required"
    assert result["persistent_failure"] is True


def test_budget_exhaustion_has_distinct_reason() -> None:
    result = connection_status({"latest": {"outcome": "budget_exhausted"}}, configured=True)
    assert result["status"] == "partial"
    reason = result["reason"]
    assert isinstance(reason, str) and "download budget" in reason

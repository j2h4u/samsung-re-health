from __future__ import annotations

import http.client
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from .unix_http import UnixHTTPConnection

_MAX_RESPONSE_BYTES = 65536
_PERSISTENT_FAILURE_COUNT = 2


def _timestamp(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        return None


def _connection_state(latest: dict[str, object], last_success: str | None) -> str:
    outcome = latest.get("outcome")
    failure_reason = latest.get("failure_reason")
    if outcome in ("error", "timeout", "partial") and failure_reason in (
        "login_required",
        "cloud_unreachable",
        "sync_failed",
    ):
        return cast(str, failure_reason)
    if outcome in ("partial", "budget_exhausted"):
        return "partial"
    if outcome in ("error", "timeout"):
        return "sync_failed"
    if last_success and datetime.now(UTC) - datetime.fromisoformat(last_success) >= timedelta(
        minutes=60
    ):
        # Two 30-minute intervals without a successful run indicate stale data.
        return "stale"
    return "healthy" if last_success else "pending"


def _failure_streak(status: dict[str, object]) -> dict[str, object]:
    reason = status.get("connection_failure_reason")
    reason = reason if reason in ("login_required", "cloud_unreachable") else None
    since = _timestamp(status.get("connection_failure_since"))
    last = _timestamp(status.get("connection_failure_last_at"))
    count = status.get("connection_failure_count")
    count = count if type(count) is int and count > 0 else 0
    persistent = bool(
        reason
        and count >= _PERSISTENT_FAILURE_COUNT
        and since
        and last
        and datetime.fromisoformat(last) - datetime.fromisoformat(since) >= timedelta(minutes=15)
    )
    return {
        "connection_failure_reason": reason,
        "failure_since": since,
        "consecutive_failures": count,
        "persistent_failure": persistent,
    }


def connection_status(status: dict[str, object] | None, *, configured: bool) -> dict[str, object]:
    data = status or {}
    last_success = _timestamp(data.get("last_success"))
    next_run = _timestamp(data.get("next_slot"))
    latest = data.get("latest")
    latest = cast(dict[str, object], latest) if isinstance(latest, dict) else {}
    if not configured or status is None:
        state = "worker_unavailable" if configured else "not_configured"
    else:
        state = _connection_state(latest, last_success)
    messages: dict[str, tuple[str | None, str | None]] = {
        "not_configured": ("Background sync is not configured.", "Configure the sync worker."),
        "worker_unavailable": (
            "The sync worker is unavailable.",
            "Check that the sync worker is running.",
        ),
        "login_required": (
            "Samsung account login is required.",
            "Sign in again to Samsung Health.",
        ),
        "cloud_unreachable": (
            "Samsung Health Cloud is unreachable.",
            "Check network access and try again.",
        ),
        "sync_failed": ("The latest sync failed.", "Check the sync worker logs and retry."),
        "partial": (
            "The latest sync did not complete all data.",
            "Check the sync worker logs and retry.",
        ),
        "stale": ("No successful sync in the last 60 minutes.", "Check the sync worker and retry."),
        "pending": ("No successful sync has been recorded yet.", "Wait for a sync or request one."),
        "healthy": (None, None),
    }
    reason, action = messages[state]
    if state == "partial" and latest.get("outcome") == "budget_exhausted":
        reason = "The latest sync reached its download budget."
    return {
        "status": state,
        "last_attempt": _timestamp(latest.get("finished_at")),
        "last_success": last_success,
        "next_run": next_run,
        "reason": reason,
        "action": action,
        **_failure_streak(data),
    }


def request(path: str | Path, method: str, endpoint: str) -> dict[str, object]:
    connection = UnixHTTPConnection(path, timeout=2)
    try:
        connection.request(method, endpoint)
        response = connection.getresponse()
        body = response.read(_MAX_RESPONSE_BYTES + 1)
        if response.status not in (200, 202) or len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError("sync worker returned an invalid response")
        result = cast(object, json.loads(body))
        if not isinstance(result, dict):
            raise ValueError("sync worker returned an invalid response")
        result = cast(dict[str, object], result)
        if method == "POST" and not isinstance(result.get("run_id"), str):
            raise ValueError("sync worker returned no run ID")
        return result
    except http.client.HTTPException as exc:
        raise ValueError("sync worker returned an invalid response") from exc
    finally:
        connection.close()

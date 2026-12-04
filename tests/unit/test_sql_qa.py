import io
import json
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud import health_sql, sql_worker
from samsung_health_cloud.exceptions import SamsungHealthCloudError, UsageError
from samsung_health_cloud.metric_forms import MetricForm
from samsung_health_cloud.sql_projection import ProjectionContext, _summary_rows


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (None, {"result": {"rows": [[1]]}}),
        (UsageError("bad request"), {"error": "bad request"}),
        (
            SamsungHealthCloudError("SQL projection deadline exceeded"),
            {"error": "SQL projection deadline exceeded"},
        ),
        (SamsungHealthCloudError("private detail"), {"error": "SQL query worker failed"}),
        (
            ValueError("private detail"),
            {"error": "SQL query worker exceeded its resource limits or failed"},
        ),
    ],
)
def test_worker_response_is_bounded_and_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
    failure: Exception | None,
    expected: dict[str, object],
) -> None:
    def query(*_args: object, **_kwargs: object) -> dict[str, object]:
        if failure is not None:
            raise failure
        return {"rows": [[1]]}

    monkeypatch.setattr(health_sql, "query", query)
    monkeypatch.setattr(sql_worker, "_limit_memory", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"cache_path": str(tmp_path / "cache.sqlite3"), "timezone": "UTC"})),
    )
    sql_worker._main()
    assert json.loads(capsysbinary.readouterr().out) == expected


def test_summary_rows_project_only_numeric_myotest_scores() -> None:
    instant = 1_704_067_200_000
    forms = (MetricForm("score", "summary", "additional_internal", "overall_score", "asymmetry"),)
    context = ProjectionContext(
        instant,
        instant,
        instant,
        instant,
        ZoneInfo("UTC"),
        {},
        lambda *_args: (None, "", "", None),
    )
    payload: dict[object, object] = {
        "data": [
            None,
            {"service_name": "Other"},
            {"service_name": "Myotest", "advanced_metrics": "invalid"},
            {
                "service_name": "Myotest",
                "advanced_metrics": [None, {"data_type": "asymmetry", "overall_score": 3.5}],
            },
        ]
    }
    rows = list(_summary_rows(forms, payload, {"start_time": instant}, "id", context))
    assert rows == [("id", instant, "2024-01-01", "id", 3.5)]
    assert (
        list(
            _summary_rows(
                forms,
                payload,
                {"start_time": instant},
                "id",
                ProjectionContext(
                    instant + 1,
                    instant + 1,
                    instant,
                    instant,
                    ZoneInfo("UTC"),
                    {},
                    lambda *_args: (None, "", "", None),
                ),
            )
        )
        == []
    )

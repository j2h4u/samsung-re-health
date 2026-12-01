from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud import analysis_request, cli_reports
from samsung_health_cloud.analysis_engine import period_bounds
from samsung_health_cloud.cli import build_parser
from samsung_health_cloud.exceptions import UsageError


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 15, tzinfo=tz)


class Engine:
    def __init__(self, *args, **kwargs):
        self.calls = []

    def exercise(self, since, until):
        self.calls.append((since, until))
        return {"interval": [since, until]}


@pytest.mark.parametrize("calendar", [False, True])
def test_cli_and_sdk_exercise_comparison(monkeypatch, calendar):
    monkeypatch.setattr(analysis_request, "datetime", FixedDatetime)
    monkeypatch.setattr(cli_reports, "datetime", FixedDatetime)
    engine = Engine()
    monkeypatch.setattr(cli_reports, "HealthAnalysisEngine", lambda *a, **kw: engine)
    selectors = (
        ["--period", "month"] if calendar else ["--since", "2026-03-10", "--until", "2026-03-12"]
    )
    args = build_parser().parse_args(["analyze", "exercise", *selectors, "--compare", "previous"])
    cli_result = cli_reports.analysis_report(args, object(), [])
    cli_calls = engine.calls[:]
    engine.calls.clear()
    result = analysis_request.analyze_health(
        engine,
        None,
        SimpleNamespace(timezone=ZoneInfo("UTC")),
        "exercise",
        period="month" if calendar else None,
        latest=False,
        since=None if calendar else "2026-03-10",
        until=None if calendar else "2026-03-12",
        all_history=False,
        compare="previous",
    )
    assert engine.calls == cli_calls
    if calendar:
        assert engine.calls[1] == period_bounds(
            "month", date(2026, 3, 15), offset=-1, tz=ZoneInfo("UTC")
        )
    else:
        start, end = engine.calls[0]
        assert engine.calls[1] == (start - (end - start + 1), start - 1)
    assert cli_result["comparison_previous"] == result["comparison"]["previous_period"]


@pytest.mark.parametrize(
    "selectors", [["--all-history"], ["--since", "2026-03-10"], ["--until", "2026-03-12"]]
)
def test_open_exercise_comparison_rejected_before_reads(selectors):
    args = build_parser().parse_args(["analyze", "exercise", *selectors, "--compare", "previous"])
    with pytest.raises(ValueError, match="bounded interval"):
        cli_reports.validate_analysis_args(args)
    engine = Engine()
    with pytest.raises(UsageError, match="bounded interval"):
        analysis_request.analyze_health(
            engine,
            None,
            SimpleNamespace(timezone=ZoneInfo("UTC")),
            "exercise",
            period=None,
            latest=False,
            since=args.since,
            until=args.until,
            all_history=args.all_history,
            compare="previous",
        )
    assert engine.calls == []

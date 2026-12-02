from datetime import date, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from samsung_health_cloud import analysis_request, cli_reports
from samsung_health_cloud.analysis_engine import HealthAnalysisEngine, period_bounds
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.cli_parser import CliArgs, build_parser
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.exceptions import UsageError
from samsung_health_cloud.models import ManifestInfo


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None):
        return cls(2026, 3, 15, tzinfo=tz)


class Engine(HealthAnalysisEngine):
    def __init__(
        self,
        cache: HealthCache,
        *,
        timezone: str | ZoneInfo = "UTC",
        calls: list[tuple[int, int]] | None = None,
    ) -> None:
        super().__init__(cache, timezone=timezone)
        self.calls = calls if calls is not None else []

    def exercise(self, since_ms: int, until_ms: int) -> dict[str, object]:
        self.calls.append((since_ms, until_ms))
        return {"interval": [since_ms, until_ms]}


class EmptyCatalog:
    def load(self) -> list[ManifestInfo]:
        return []


@pytest.mark.parametrize("calendar", [False, True])
def test_cli_and_sdk_exercise_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calendar: bool
):
    monkeypatch.setattr(analysis_request, "datetime", FixedDatetime)
    monkeypatch.setattr(cli_reports, "datetime", FixedDatetime)
    cache = HealthCache(tmp_path / "cache.sqlite3")
    calls: list[tuple[int, int]] = []
    engine = Engine(cache, calls=calls)

    def build_engine(_cache: HealthCache, *, timezone: str | ZoneInfo) -> Engine:
        return Engine(_cache, timezone=timezone, calls=calls)

    monkeypatch.setattr(cli_reports, "HealthAnalysisEngine", build_engine)
    selectors = (
        ["--period", "month"] if calendar else ["--since", "2026-03-10", "--until", "2026-03-12"]
    )
    args = build_parser().parse_args(
        ["analyze", "exercise", *selectors, "--compare", "previous"], namespace=CliArgs()
    )
    cli_result = cli_reports.analysis_report(args, cache, [])
    cli_calls = engine.calls[:]
    engine.calls.clear()
    result = analysis_request.analyze_health(
        engine,
        EmptyCatalog(),
        HealthConfig(cache_path=tmp_path / "cache.sqlite3", timezone=ZoneInfo("UTC")),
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
    comparison = result["comparison"]
    assert isinstance(comparison, dict)
    assert cli_result["comparison_previous"] == comparison["previous_period"]


@pytest.mark.parametrize(
    "selectors", [["--all-history"], ["--since", "2026-03-10"], ["--until", "2026-03-12"]]
)
def test_open_exercise_comparison_rejected_before_reads(tmp_path: Path, selectors: list[str]):
    args = build_parser().parse_args(
        ["analyze", "exercise", *selectors, "--compare", "previous"], namespace=CliArgs()
    )
    with pytest.raises(ValueError, match="bounded interval"):
        cli_reports.validate_analysis_args(args)
    engine = Engine(HealthCache(tmp_path / "cache.sqlite3"))
    with pytest.raises(UsageError, match="bounded interval"):
        analysis_request.analyze_health(
            engine,
            EmptyCatalog(),
            HealthConfig(cache_path=tmp_path / "cache.sqlite3", timezone=ZoneInfo("UTC")),
            "exercise",
            period=None,
            latest=False,
            since=args.since,
            until=args.until,
            all_history=args.all_history,
            compare="previous",
        )
    assert engine.calls == []

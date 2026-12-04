import pathlib
from datetime import date
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from conftest import seed_published_catalog
from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.cli import build_parser
from samsung_health_cloud.cli_parser import CliArgs
from samsung_health_cloud.cli_reports import analysis_report, daily_report


def document(data: dict[str, object]) -> dict[str, object]:
    return {"data": data, "files": [], "downloadUrls": [], "needToDecrypt": False}


@pytest.fixture
def health(tmp_path: pathlib.Path) -> tuple[HealthCache, SamsungHealthLocalClient]:
    path = tmp_path / "cache.sqlite3"
    cache = HealthCache(path)
    cache.upsert_documents(
        "com.samsung.shealth.step_daily_trend",
        [
            document(
                {
                    "datauuid": "step",
                    "day_time": 1767312000000,
                    "update_time": 1767312000000,
                    "source_type": -2,
                    "count": 7500,
                    "distance": 5200,
                    "calorie": 250,
                }
            )
        ],
    )
    cache.upsert_documents(
        "com.samsung.health.sleep",
        [
            document(
                {
                    "datauuid": "sleep",
                    "start_time": 1767312000000,
                    "end_time": 1767340800000,
                    "efficiency": 88,
                }
            )
        ],
    )
    cache.upsert_documents(
        "com.samsung.health.weight",
        [
            document(
                {
                    "datauuid": "weight",
                    "start_time": 1767312000000,
                    "weight": 70.5,
                }
            )
        ],
    )
    seed_published_catalog(path)
    return cache, SamsungHealthLocalClient(HealthConfig(cache_path=path, timezone=ZoneInfo("UTC")))


@pytest.mark.parametrize(
    "query, options",
    [
        ("night", ["--latest"]),
        ("distance", ["--since", "2026-01-02", "--until", "2026-01-02", "--compare", "previous"]),
        ("weight", ["--since", "2026-01-02", "--until", "2026-01-02"]),
        ("weight", ["--latest"]),
    ],
)
def test_cli_and_client_analysis_share_results(
    health: tuple[HealthCache, SamsungHealthLocalClient], query: str, options: list[str]
):
    cache, client = health
    args = cast(CliArgs, build_parser().parse_args(["analyze", query, *options]))
    cli_result = analysis_report(args, cache, cache.load())
    selected = {"night": "sleep", "distance": "activity"}.get(query, query)
    sdk_result = client.analyze(
        selected, latest=args.latest, since=args.since, until=args.until, compare=args.compare
    )
    if selected == "activity":
        assert cli_result.pop("period") == "week"
    elif selected == "weight" and not args.latest:
        cli_result.pop("since_ms")
        cli_result.pop("until_ms")
    assert cli_result == sdk_result


def test_summary_cli_and_client_share_date_and_data(
    health: tuple[HealthCache, SamsungHealthLocalClient],
):
    cache, client = health
    assert daily_report("summary", cache, "2026-01-02", "UTC") == client.summary(date(2026, 1, 2))


def test_full_exercise_manifest_keeps_cli_generic_envelope(
    health: tuple[HealthCache, SamsungHealthLocalClient],
):
    cache, _ = health
    args = cast(
        CliArgs,
        build_parser().parse_args(["analyze", "com.samsung.health.exercise", "--all-history"]),
    )
    result = analysis_report(args, cache, cache.load())
    assert result["since_ms"] == 0
    assert "fields" in result

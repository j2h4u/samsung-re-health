import argparse
import os
import pathlib
from collections.abc import Iterator
from typing import Protocol, cast

import httpx
import pytest

from conftest import seed_published_catalog
from samsung_health_cloud import cli
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.cli import (
    _limited,
    build_parser,
)
from samsung_health_cloud.cli_parser import CliArgs
from samsung_health_cloud.cli_reports import (
    schema_report,
    validate_analysis_args,
)


class ParsedSpecializedArgs(Protocol):
    format: str
    day: str
    no_sync: bool


def _parse_cli_args(parser: argparse.ArgumentParser, argv: list[str]) -> CliArgs:
    return parser.parse_args(argv, namespace=CliArgs())


# PLR0914/PLR0915: one parser contract test covers every supported read-only command.
def test_cli_exposes_complete_read_only_commands(tmp_path: pathlib.Path):  # noqa: PLR0914, PLR0915
    parser = build_parser()
    sleep_output = tmp_path / "sleep.jsonl"
    export_root = tmp_path / "health"
    status = _parse_cli_args(parser, ["status"])
    doctor = _parse_cli_args(parser, ["doctor"])
    listing = _parse_cli_args(parser, ["manifests", "list"])
    show = _parse_cli_args(parser, ["manifests", "show", "com.samsung.health.sleep"])
    read_all = _parse_cli_args(
        parser,
        [
            "read",
            "com.samsung.health.step_count",
            "--all",
            "--format",
            "jsonl",
            "--since",
            "2026-01-01",
        ],
    )
    export = _parse_cli_args(
        parser,
        [
            "export",
            "com.samsung.health.sleep",
            "--output",
            str(sleep_output),
            "--until",
            "2026-12-31",
        ],
    )
    export_all = _parse_cli_args(parser, ["export-all", "--output-dir", str(export_root)])
    documents = _parse_cli_args(
        parser,
        [
            "documents",
            "com.samsung.health.step_count",
            "--schema-revision",
            "5",
            "--limit",
            "1",
        ],
    )
    summary = _parse_cli_args(parser, ["summary", "2026-08-28"])
    steps = _parse_cli_args(parser, ["steps", "2026-08-28"])
    sleep = _parse_cli_args(parser, ["sleep", "2026-08-28"])
    heart_rate = _parse_cli_args(parser, ["heart-rate", "2026-08-28"])
    weight = _parse_cli_args(parser, ["weight"])
    sync = _parse_cli_args(parser, ["sync", "--force"])
    cache_status = _parse_cli_args(parser, ["cache-status"])
    types = _parse_cli_args(parser, ["types", "sleep"])
    data = _parse_cli_args(
        parser,
        [
            "data",
            "exercise",
            "--since",
            "2026-01-01",
            "--limit",
            "50",
            "--offset",
            "100",
        ],
    )
    inventory = _parse_cli_args(parser, ["inventory", "exercise"])
    schema = _parse_cli_args(parser, ["schema", "sleep"])
    analyze_sleep = _parse_cli_args(parser, ["analyze", "sleep", "--latest", "--no-sync"])
    analyze_week = _parse_cli_args(
        parser, ["analyze", "activity", "--period", "week", "--compare", "previous"]
    )
    analyze_exercise = _parse_cli_args(parser, ["analyze", "exercise", "--all-history"])

    assert status.command == "status"
    assert doctor.command == "doctor"
    assert listing.manifests_command == "list"
    assert show.manifest_id == "com.samsung.health.sleep"
    assert read_all.all is True
    assert cast(ParsedSpecializedArgs, read_all).format == "jsonl"
    assert read_all.since == "2026-01-01"
    assert export.output == sleep_output
    assert export.until == "2026-12-31"
    assert export_all.output_dir == export_root
    assert documents.schema_revision == 5
    assert cast(ParsedSpecializedArgs, summary).day == "2026-08-28"
    assert steps.command == "steps"
    assert sleep.command == "sleep"
    assert heart_rate.command == "heart-rate"
    assert weight.command == "weight"
    assert sync.force is True
    assert cache_status.command == "cache-status"
    assert types.filter == "sleep"
    assert data.query == "exercise" and data.limit == 50 and data.offset == 100
    assert inventory.query == "exercise"
    assert schema.query == "sleep"
    assert analyze_sleep.latest and cast(ParsedSpecializedArgs, analyze_sleep).no_sync
    assert analyze_week.period == "week" and analyze_week.compare == "previous"
    assert analyze_exercise.all_history
    help_text = parser.format_help()
    assert "upsert" not in help_text
    assert "delete" not in help_text
    assert "deregister" not in help_text


def test_schema_report_proves_every_account_field_has_semantics_or_neutral_fallback(
    tmp_path: pathlib.Path,
):
    cache = HealthCache(tmp_path / "health.sqlite3")
    cache.upsert_documents(
        "com.samsung.health.weight",
        [
            {
                "data": {"datauuid": "a", "start_time": 1, "weight": 70.0, "future": 9},
                "files": [],
                "downloadUrls": [],
                "needToDecrypt": False,
            }
        ],
    )
    manifests = [ManifestInfo("com.samsung.health.weight", 1, 1)]

    report = schema_report(cache, manifests, None)

    assert report["observed_manifest_fields"] == 4
    assert report["officially_documented_manifest_fields"] == 2
    assert report["official_schema_convention_manifest_fields"] == 1
    assert report["raw_fallback_manifest_fields"] == 1
    assert report["ignored_fields"] == 0
    assert report["coverage_percent"] == 100.0


def test_analysis_rejects_an_inverted_explicit_interval():
    args = build_parser().parse_args(
        [
            "analyze",
            "weight",
            "--since",
            "2026-08-02",
            "--until",
            "2026-08-01",
        ],
        namespace=CliArgs(),
    )

    with pytest.raises(ValueError, match="since must not be after until"):
        validate_analysis_args(args)


def test_analysis_rejects_options_that_a_specialized_analyzer_would_ignore():
    parser = build_parser()
    sleep = parser.parse_args(["analyze", "sleep", "--period", "week"], namespace=CliArgs())
    exercise = parser.parse_args(["analyze", "exercise", "--latest"], namespace=CliArgs())
    generic = parser.parse_args(
        ["analyze", "weight", "--latest", "--since", "2026-01-01"], namespace=CliArgs()
    )

    with pytest.raises(ValueError, match="sleep analysis only supports --latest"):
        validate_analysis_args(sleep)
    with pytest.raises(ValueError, match="--latest is not supported for exercise"):
        validate_analysis_args(exercise)
    with pytest.raises(ValueError, match="--latest cannot be combined"):
        validate_analysis_args(generic)


def test_limited_does_not_consume_an_extra_cloud_record():
    consumed = []

    def records() -> Iterator[dict[str, object]]:
        for value in range(4):
            consumed.append(value)
            yield {"value": value}

    assert list(_limited(records(), 2)) == [{"value": 0}, {"value": 1}]
    assert consumed == [0, 1]


def test_cli_redacts_network_exception_details(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    seed_published_catalog(os.environ["SAMSUNG_HEALTH_CACHE"])

    def fail_service(_client: object, _store: object, _master: object, _profile: object) -> None:
        raise httpx.ConnectError("request URL contained secret-material")

    monkeypatch.setattr("samsung_health_cloud.cloud_operations.cloud_service", fail_service)
    result = cli.main(["sync"])
    captured = capsys.readouterr()
    assert result in (2, 4)
    assert "network request failed" in captured.err
    assert "secret-material" not in captured.err


def test_status_reports_corrupt_state_without_traceback(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state.json"
    state.write_text("not-json")
    state.chmod(0o600)
    result = cli.main(["--state", str(state), "status"])
    captured = capsys.readouterr()
    assert result in (2, 5)
    assert "error:" in captured.err
    assert "Traceback" not in captured.err


def test_cli_online_commands_with_mock_transport(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    import json

    master_path = tmp_path / "master.json"
    master_path.write_text(
        json.dumps(
            {
                "schema": "io.github.charlesbel.samsung-account.master",
                "schema_version": 1,
                "generation": "gen-1",
                "created_at": 100,
                "updated_at": 100,
                "account": {"login_id": "user@example.invalid"},
                "installation": {"physical_address": "addr"},
                "identity": {
                    "auth_server_url": "https://account.samsung.com",
                    "userauth_token": "tok",
                },
            }
        ),
        encoding="utf-8",
    )
    master_path.chmod(0o600)

    state_path = tmp_path / "state.json"
    cache_path = tmp_path / "cache.sqlite3"
    seed_published_catalog(cache_path)
    monkeypatch.setenv("SAMSUNG_HEALTH_CACHE", str(cache_path))

    # PLR0911: distinct mocked endpoint responses preserve each CLI branch case.
    def mock_handler(request: httpx.Request) -> httpx.Response:  # noqa: PLR0911
        url = str(request.url)
        if "authorize" in url:
            return httpx.Response(200, json={"code": "auth-code", "auth_data": {"userId": "uid"}})
        if "oauth2/token" in url:
            return httpx.Response(
                200,
                json={
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "userId": "uid",
                    "expires_in": 3600,
                    "refresh_token_expires_in": 7200,
                    "token_type": "bearer",
                },
            )
        if "/identity/v1/register" in url:
            return httpx.Response(200, json={"registrationId": "reg-1"})
        if "/identity/v1/tokens" in url:
            return httpx.Response(
                200,
                json={
                    "tokenType": "Bearer",
                    "accessToken": "cloud-tok",
                    "expiresAt": 9_999_999_999,
                },
            )
        if "/events" in url:
            return httpx.Response(
                200, json={"updated": [], "deleted": [], "checkPoint": 100, "hasNext": False}
            )
        if "documents" in url or "data" in url:
            return httpx.Response(
                200, json={"documents": [], "pagingStartedAt": 100, "hasNext": False}
            )
        return httpx.Response(200, json={})

    client_class = httpx.Client

    def mock_client(**_kwargs: object) -> httpx.Client:
        return client_class(transport=httpx.MockTransport(mock_handler))

    monkeypatch.setattr(httpx, "Client", mock_client)

    # 1. init
    res_init = cli.main(["--master-state", str(master_path), "--state", str(state_path), "init"])
    assert res_init == 0

    # 2. sync
    res_sync = cli.main(
        [
            "--master-state",
            str(master_path),
            "--state",
            str(state_path),
            "--cache",
            str(cache_path),
            "sync",
        ]
    )
    assert res_sync == 0

    # 3. read
    res_read = cli.main(
        [
            "--master-state",
            str(master_path),
            "--state",
            str(state_path),
            "read",
            "com.samsung.health.sleep",
            "--limit",
            "5",
        ]
    )
    assert res_read == 0

    # 4. export
    export_file = tmp_path / "export.jsonl"
    res_exp = cli.main(
        [
            "--master-state",
            str(master_path),
            "--state",
            str(state_path),
            "export",
            "com.samsung.health.sleep",
            "--output",
            str(export_file),
        ]
    )
    assert res_exp == 0

    # 5. export-all
    export_dir = tmp_path / "export_dir"
    res_exp_all = cli.main(
        [
            "--master-state",
            str(master_path),
            "--state",
            str(state_path),
            "export-all",
            "--output-dir",
            str(export_dir),
        ]
    )
    assert res_exp_all == 0


def test_cli_canonical_and_legacy_prog_deprecation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    import sys

    seed_published_catalog(os.environ["SAMSUNG_HEALTH_CACHE"])

    # 1. Canonical executable name: no deprecation warning
    monkeypatch.setattr(sys, "argv", ["/usr/bin/samsung-re-health", "types"])
    exit_code = cli.main(["types"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "deprecated" not in captured.err

    # 2. Legacy alias 'samsung-health': deprecation warning on stderr
    monkeypatch.setattr(sys, "argv", ["/usr/bin/samsung-health", "types"])
    exit_code = cli.main(["types"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert (
        "Warning: 'samsung-health' CLI command is deprecated; please use 'samsung-re-health'."
        in captured.err
    )

    # 3. Legacy alias 'samsung-health-cloud': deprecation warning on stderr
    monkeypatch.setattr(sys, "argv", ["/usr/bin/samsung-health-cloud", "types"])
    exit_code = cli.main(["types"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert (
        "Warning: 'samsung-health-cloud' CLI command is deprecated; please use 'samsung-re-health'."
        in captured.err
    )


def test_parser_prog_name():
    parser = build_parser()
    assert parser.prog == "samsung-re-health"
    assert "Unofficial reverse-engineered" in (parser.description or "")


def test_partial_result_exit_code_contract() -> None:
    assert cli._partial_result_exit(0) == 0
    assert cli._partial_result_exit(1) == 6
    assert cli._partial_result_exit(99) == 6


def test_online_data_syncs_before_reading_the_same_manifest(monkeypatch: pytest.MonkeyPatch):
    manifest = ManifestInfo("com.samsung.health.weight", 1, 1)
    args = build_parser().parse_args(["data", "weight", "--limit", "1"], namespace=CliArgs())
    events = []

    class Cache:
        def records(
            self,
            manifest_id: str,
            *,
            since_ms: int | None,
            until_ms: int | None,
            limit: int,
            offset: int,
        ) -> list[dict[str, object]]:
            _ = since_ms, until_ms
            assert (limit, offset) == (-1, 0)
            events.append(("read", manifest_id))
            return [{"value": 70}, {"value": 71}]

    def sync(
        _cache: object,
        _data_client: object,
        _cloud_authorization: str,
        manifests: list[ManifestInfo],
        **_kwargs: object,
    ) -> None:
        events.append(("sync", manifests[0].manifest_id))

    from samsung_health_cloud import cloud_operations

    monkeypatch.setattr(cloud_operations, "sync_manifests", sync)
    from samsung_health_cloud.data import CloudDataClient
    from samsung_health_cloud.state import HealthState

    result, status = cast(
        tuple[dict[str, object], int],
        cli._online_data(
            args,
            cast(HealthCache, Cache()),
            [manifest],
            cast(CloudDataClient, object()),
            HealthState(),
        ),
    )

    assert events == [("sync", manifest.manifest_id), ("read", manifest.manifest_id)]
    assert status == 0
    assert result["records"] == [{"value": 70}]
    assert result["next_offset"] == 1


def test_exercise_analysis_compares_equivalent_previous_interval(monkeypatch: pytest.MonkeyPatch):
    from samsung_health_cloud import cli_reports

    calls = []

    class Engine:
        def __init__(self, cache: object, *, timezone: str):
            pass

        def exercise(self, since: int, until: int) -> dict[str, list[int]]:
            calls.append((since, until))
            return {"interval": [since, until]}

    monkeypatch.setattr(cli_reports, "HealthAnalysisEngine", Engine)
    args = build_parser().parse_args(
        [
            "analyze",
            "exercise",
            "--since",
            "2026-01-02",
            "--until",
            "2026-01-02",
            "--compare",
            "previous",
        ],
        namespace=CliArgs(),
    )
    result = cli_reports.analysis_report(args, cast(HealthCache, object()), [])

    assert len(calls) == 2
    width = calls[0][1] - calls[0][0] + 1
    assert calls[1] == (calls[0][0] - width, calls[0][1] - width)
    comparison = cast(dict[str, object], result["comparison_previous"])
    assert comparison["interval"] == list(calls[1])

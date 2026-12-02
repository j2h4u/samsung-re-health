import os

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
from samsung_health_cloud.cli_reports import (
    schema_report,
    validate_analysis_args,
)


def test_cli_exposes_complete_read_only_commands():
    parser = build_parser()
    status = parser.parse_args(["status"])
    doctor = parser.parse_args(["doctor"])
    listing = parser.parse_args(["manifests", "list"])
    show = parser.parse_args(["manifests", "show", "com.samsung.health.sleep"])
    read_all = parser.parse_args(
        [
            "read",
            "com.samsung.health.step_count",
            "--all",
            "--format",
            "jsonl",
            "--since",
            "2026-01-01",
        ]
    )
    export = parser.parse_args(
        [
            "export",
            "com.samsung.health.sleep",
            "--output",
            "/tmp/sleep.jsonl",
            "--until",
            "2026-12-31",
        ]
    )
    export_all = parser.parse_args(["export-all", "--output-dir", "/tmp/health"])
    documents = parser.parse_args(
        [
            "documents",
            "com.samsung.health.step_count",
            "--schema-revision",
            "5",
            "--limit",
            "1",
        ]
    )
    summary = parser.parse_args(["summary", "2026-08-28"])
    steps = parser.parse_args(["steps", "2026-08-28"])
    sleep = parser.parse_args(["sleep", "2026-08-28"])
    heart_rate = parser.parse_args(["heart-rate", "2026-08-28"])
    weight = parser.parse_args(["weight"])
    sync = parser.parse_args(["sync", "--force"])
    cache_status = parser.parse_args(["cache-status"])
    types = parser.parse_args(["types", "sleep"])
    data = parser.parse_args(
        [
            "data",
            "exercise",
            "--since",
            "2026-01-01",
            "--limit",
            "50",
            "--offset",
            "100",
        ]
    )
    inventory = parser.parse_args(["inventory", "exercise"])
    schema = parser.parse_args(["schema", "sleep"])
    analyze_sleep = parser.parse_args(["analyze", "sleep", "--latest", "--no-sync"])
    analyze_week = parser.parse_args(
        ["analyze", "activity", "--period", "week", "--compare", "previous"]
    )
    analyze_exercise = parser.parse_args(["analyze", "exercise", "--all-history"])

    assert status.command == "status"
    assert doctor.command == "doctor"
    assert listing.manifests_command == "list"
    assert show.manifest_id == "com.samsung.health.sleep"
    assert read_all.all is True
    assert read_all.format == "jsonl"
    assert read_all.since == "2026-01-01"
    assert str(export.output) == "/tmp/sleep.jsonl"
    assert export.until == "2026-12-31"
    assert str(export_all.output_dir) == "/tmp/health"
    assert documents.schema_revision == 5
    assert summary.day == "2026-08-28"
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
    assert analyze_sleep.latest and analyze_sleep.no_sync
    assert analyze_week.period == "week" and analyze_week.compare == "previous"
    assert analyze_exercise.all_history
    help_text = parser.format_help()
    assert "upsert" not in help_text
    assert "delete" not in help_text
    assert "deregister" not in help_text


def test_schema_report_proves_every_account_field_has_semantics_or_neutral_fallback(
    tmp_path,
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
        ]
    )

    with pytest.raises(ValueError, match="since must not be after until"):
        validate_analysis_args(args)


def test_analysis_rejects_options_that_a_specialized_analyzer_would_ignore():
    sleep = build_parser().parse_args(["analyze", "sleep", "--period", "week"])
    exercise = build_parser().parse_args(["analyze", "exercise", "--latest"])
    generic = build_parser().parse_args(["analyze", "weight", "--latest", "--since", "2026-01-01"])

    with pytest.raises(ValueError, match="sleep analysis only supports --latest"):
        validate_analysis_args(sleep)
    with pytest.raises(ValueError, match="--latest is not supported for exercise"):
        validate_analysis_args(exercise)
    with pytest.raises(ValueError, match="--latest cannot be combined"):
        validate_analysis_args(generic)


def test_limited_does_not_consume_an_extra_cloud_record():
    consumed = []

    def records():
        for value in range(4):
            consumed.append(value)
            yield {"value": value}

    assert list(_limited(records(), 2)) == [{"value": 0}, {"value": 1}]
    assert consumed == [0, 1]


def test_cli_redacts_network_exception_details(monkeypatch, capsys):
    seed_published_catalog(os.environ["SAMSUNG_HEALTH_CACHE"])

    def fail_service(client, store, master, profile):
        raise httpx.ConnectError("request URL contained secret-material")

    monkeypatch.setattr("samsung_health_cloud.cloud_operations.cloud_service", fail_service)
    result = cli.main(["sync"])
    captured = capsys.readouterr()
    assert result in (2, 4)
    assert "network request failed" in captured.err
    assert "secret-material" not in captured.err


def test_status_reports_corrupt_state_without_traceback(tmp_path, capsys):
    state = tmp_path / "state.json"
    state.write_text("not-json")
    state.chmod(0o600)
    result = cli.main(["--state", str(state), "status"])
    captured = capsys.readouterr()
    assert result in (2, 5)
    assert "error:" in captured.err
    assert "Traceback" not in captured.err


def test_cli_online_commands_with_mock_transport(tmp_path, monkeypatch):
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

    def mock_handler(request: httpx.Request) -> httpx.Response:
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


def test_cli_canonical_and_legacy_prog_deprecation(monkeypatch, capsys):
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
    assert "Unofficial reverse-engineered" in parser.description


def test_partial_result_exit_code_contract() -> None:
    assert cli._partial_result_exit(0) == 0
    assert cli._partial_result_exit(1) == 6
    assert cli._partial_result_exit(99) == 6


def test_online_data_syncs_before_reading_the_same_manifest(monkeypatch):
    from types import SimpleNamespace

    manifest = ManifestInfo("com.samsung.health.weight", 1, 1)
    args = build_parser().parse_args(["data", "weight", "--limit", "1"])
    events = []

    class Cache:
        def records(self, manifest_id, *, since_ms, until_ms, limit, offset):
            assert (limit, offset) == (-1, 0)
            events.append(("read", manifest_id))
            return [{"value": 70}, {"value": 71}]

    def sync(cache, data_client, cloud_authorization, manifests, **kwargs):
        events.append(("sync", manifests[0].manifest_id))

    from samsung_health_cloud import cloud_operations

    monkeypatch.setattr(cloud_operations, "sync_manifests", sync)
    result, status = cli._online_data(
        args, Cache(), [manifest], object(), SimpleNamespace(cloud_token="x")
    )

    assert events == [("sync", manifest.manifest_id), ("read", manifest.manifest_id)]
    assert status == 0
    assert result["records"] == [{"value": 70}]
    assert result["next_offset"] == 1


def test_exercise_analysis_compares_equivalent_previous_interval(monkeypatch):
    from samsung_health_cloud import cli_reports

    calls = []

    class Engine:
        def __init__(self, cache, *, timezone):
            pass

        def exercise(self, since, until):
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
        ]
    )
    result = cli_reports.analysis_report(args, object(), [])

    assert len(calls) == 2
    width = calls[0][1] - calls[0][0] + 1
    assert calls[1] == (calls[0][0] - width, calls[0][1] - width)
    assert result["comparison_previous"]["interval"] == list(calls[1])

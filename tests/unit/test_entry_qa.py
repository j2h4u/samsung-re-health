import io
from http import HTTPStatus
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO, cast
from unittest.mock import Mock

import pytest

from samsung_health_cloud import account_operations, cli, cli_rpc, mcp_server
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.cli_parser import CliArgs


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], ("stdio",)),
        (["--transport", "streamable-http"], ("http", "127.0.0.1", 8000, ["127.0.0.1:8000"])),
        (
            ["--transport", "streamable-http", "--host", "::1", "--port", "80"],
            ("http", "::1", 80, ["[::1]"]),
        ),
    ],
)
def test_mcp_main_selects_transport_without_opening_sockets(
    monkeypatch: pytest.MonkeyPatch, args: list[str], expected: tuple[object, ...]
) -> None:
    server = object()
    calls = []
    events = []
    monkeypatch.delenv("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET", raising=False)
    monkeypatch.setattr(mcp_server, "create_mcp_server", lambda **_kwargs: server)
    monkeypatch.setattr(
        mcp_server, "run_stdio_server", lambda _server: calls.append(("stdio",)) or 0
    )
    monkeypatch.setattr(
        mcp_server,
        "run_http_server",
        lambda _server, host, port, allowed: calls.append(("http", host, port, allowed)) or 0,
    )
    monkeypatch.setattr(mcp_server.ops_journal, "emit", lambda *a, **kw: events.append((a, kw)))
    assert mcp_server.main(args) == 0
    assert calls == [expected]
    assert [event[0][1] for event in events] == ["started", "finished"]
    assert events[-1][1]["outcome"] == "ok"


def test_mcp_legacy_command_warns_and_failure_is_recorded(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    events = []
    monkeypatch.setattr("sys.argv", ["samsung-health-mcp"])
    monkeypatch.setattr(mcp_server, "create_mcp_server", lambda **_kwargs: object())
    monkeypatch.setattr(mcp_server.ops_journal, "emit", lambda *a, **kw: events.append((a, kw)))

    def fail(_server: object) -> None:
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(mcp_server, "run_stdio_server", fail)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        mcp_server.main([])
    assert "deprecated" in capsys.readouterr().err
    assert events[-1][1]["outcome"] == "error"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--port", "8000"], "HTTP options require"),
        (["--transport", "streamable-http", "--port", "0"], "--port must be between"),
        (["--transport", "streamable-http", "--host", "::"], "requires --allowed-host"),
        (["--transport", "streamable-http", "--allowed-host", "*.example"], "requires an exact"),
    ],
)
def test_mcp_invalid_http_options_fail_before_server_creation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str,
) -> None:
    create = Mock()
    monkeypatch.setattr(mcp_server, "create_mcp_server", create)
    with pytest.raises(SystemExit) as exc:
        mcp_server.main(args)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    create.assert_not_called()


@pytest.mark.parametrize(
    ("path", "length", "body"),
    [
        ("/wrong", "2", b"[]"),
        ("/cli", "-1", b""),
        ("/cli", "65537", b""),
        ("/cli", "invalid", b""),
        ("/cli", "1", b"{"),
        ("/cli", "2", b"{}"),
        ("/cli", "3", b"[1]"),
    ],
)
def test_rpc_rejects_malformed_requests_without_running_cli(
    monkeypatch: pytest.MonkeyPatch, path: str, length: str, body: bytes
) -> None:
    handler = object.__new__(cli_rpc._Handler)
    handler.path = path
    handler.headers = HTTPMessage()
    handler.headers["Content-Length"] = length
    handler.rfile = io.BytesIO(body)
    handler.send_error = Mock()
    run = Mock()
    monkeypatch.setattr(cli_rpc.subprocess, "run", run)
    handler.do_POST()
    handler.send_error.assert_called_once_with(HTTPStatus.BAD_REQUEST)
    run.assert_not_called()


def test_rpc_copies_output_and_reports_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = object.__new__(cli_rpc._Handler)
    handler.path = "/cli"
    handler.headers = HTTPMessage()
    handler.headers["Content-Length"] = "8"
    handler.rfile = io.BytesIO(b'["help"]')
    handler.wfile = io.BytesIO()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    monkeypatch.setenv("SAMSUNG_HEALTH_CLI_SOCKET", "synthetic")

    def run(argv: list[str], **kwargs: object) -> Mock:
        assert argv[-1] == "help"
        assert "SAMSUNG_HEALTH_CLI_SOCKET" not in cast(dict[str, str], kwargs["env"])
        cast(BinaryIO, kwargs["stdout"]).write(b"out")
        cast(BinaryIO, kwargs["stderr"]).write(b"err")
        return Mock(returncode=2)

    monkeypatch.setattr(cli_rpc.subprocess, "run", run)
    handler.do_POST()
    handler.send_response.assert_called_once_with(200)
    handler.send_header.assert_any_call("X-Exit-Code", "2")
    handler.send_header.assert_any_call("X-Stdout-Length", "3")
    handler.send_header.assert_any_call("X-Stderr-Length", "3")
    assert handler.wfile.getvalue() == b"outerr"


def test_rpc_server_exits_on_platform_without_unix_stream_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(cli_rpc.socketserver, "ThreadingUnixStreamServer", raising=False)
    with pytest.raises(SystemExit, match="requires Unix stream socket support"):
        cli_rpc.main()


@pytest.mark.parametrize(
    ("errors", "expected"),
    [([], (0, 0, 0)), ([None, "unavailable: HTTP 404"], (0, 1, 0)), (["timeout"], (6, 0, 1))],
)
def test_cache_status_counts_only_actionable_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    errors: list[str | None],
    expected: tuple[int, int, int],
) -> None:
    cache = object()
    monkeypatch.setattr(cli, "HealthCache", lambda _path: cache)

    def status(
        actual: object, *, statuses_first: bool
    ) -> tuple[dict[str, int], list[dict[str, object]]]:
        assert actual is cache and statuses_first
        return {"records": 3}, [{"error": error} for error in errors]

    monkeypatch.setattr(
        cli,
        "cache_status",
        status,
    )
    result, code = cli._cache_status(cast(CliArgs, SimpleNamespace(cache=tmp_path / "cache")))
    assert isinstance(result, dict)
    result = cast(dict[str, object], result)
    assert code == expected[0]
    assert result["synced_manifests"] == len(errors)
    assert result["unavailable_manifests"] == expected[1]
    assert result["failure_count"] == expected[2]


@pytest.mark.parametrize(
    ("command", "function"),
    [
        ("inventory", "inventory"),
        ("schema", "schema_report"),
        ("analyze", "analysis_report"),
        ("summary", "daily_report"),
    ],
)
def test_local_catalog_dispatch_uses_requested_report(
    monkeypatch: pytest.MonkeyPatch, command: str, function: str
) -> None:
    report = Mock(return_value={"report": command})
    monkeypatch.setattr(cli, function, report)
    args = SimpleNamespace(command=command, query="steps", timezone="UTC")
    assert cli._local_with_catalog(cast(CliArgs, args), cast(HealthCache, object()), []) == (
        {"report": command},
        0,
    )
    report.assert_called_once()


@pytest.mark.parametrize("available", [False, True])
def test_cli_doctor_reports_local_prerequisites(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, available: bool
) -> None:
    master, state, cache = (tmp_path / name for name in ("master", "state", "cache"))
    if available:
        for path in (master, state, cache):
            path.write_text("synthetic", encoding="utf-8")
        state.chmod(0o600)
    monkeypatch.setattr(
        account_operations,
        "HealthCache",
        lambda _path: SimpleNamespace(catalog_exists=lambda: True, load=lambda: [object()]),
    )
    result = account_operations.cli_doctor(master, state, cache)
    assert result["ok"] is available
    assert result["catalog_count"] == int(available)
    assert result["health_state_mode"] == (oct(state.stat().st_mode & 0o777) if available else None)

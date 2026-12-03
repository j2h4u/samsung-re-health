import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import closing

import pytest

from samsung_health_cloud import cli
from samsung_health_cloud.cache import HealthCache


@pytest.fixture
def cli_socket(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[pathlib.Path, None, None]:
    path = tmp_path / "admin" / "cli.sock"
    env = os.environ | {"SAMSUNG_HEALTH_CLI_SOCKET": str(path)}
    process = subprocess.Popen([sys.executable, "-m", "samsung_health_cloud.cli_rpc"], env=env)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if path.exists():
                break
            if process.poll() is not None:
                pytest.fail("CLI service exited")
            time.sleep(0.02)
        assert path.exists()
        monkeypatch.setenv("SAMSUNG_HEALTH_CLI_SOCKET", str(path))
        yield path
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_cli_rpc_preserves_help_and_parse_errors(
    cli_socket: pathlib.Path, capsys: pytest.CaptureFixture[str]
):
    assert cli_socket.stat().st_mode & 0o777 == 0o600
    assert cli_socket.parent.stat().st_mode & 0o777 == 0o700
    assert cli.main(["--help"]) == 0
    assert "usage:" in capsys.readouterr().out
    assert cli.main(["invalid-command"]) == 2
    assert "invalid choice" in capsys.readouterr().out


@pytest.mark.usefixtures("cli_socket")
def test_cli_rpc_runs_export_on_server(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]):
    output = tmp_path / "manifest.json"
    cache = tmp_path / "cache"
    with closing(HealthCache(cache)._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES ('com.samsung.health.synthetic', 1, 1, '')")
    assert cli.main(["--cache", str(cache), "manifests", "export", str(output)]) == 0
    assert output.is_file()
    assert str(output) in capsys.readouterr().out


def test_cli_rpc_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("SAMSUNG_HEALTH_CLI_SOCKET", str(tmp_path / "missing.sock"))
    assert cli.main(["status"]) == 5
    assert "CLI service unavailable" in capsys.readouterr().err

import json
import shlex
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from deploy import login
from deploy.metric_registry_sources import SourceError, _read_registry

from samsung_health_cloud import HealthConfig, SamsungHealthLocalClient


@pytest.mark.parametrize("existing_callback", [True, False])
def test_login_completes_synthetic_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_callback: bool
) -> None:
    home = tmp_path / "home with spaces"
    home.mkdir()
    callback = home / "callback"
    if existing_callback:
        callback.touch()
    browser = tmp_path / "chromium-fixture" / "chrome-linux" / "chrome"
    browser.parent.mkdir(parents=True)
    browser.touch()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setenv("SAMSUNG_VNC_PASSWORD", "12345678")
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[0] == "/usr/bin/x11vnc":
            (home / "vnc.pass").touch()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(login.subprocess, "run", run)
    monkeypatch.setattr(
        login.subprocess,
        "check_output",
        lambda _command: json.dumps(
            {"data": {"redirect_file": str(callback), "login_url": "https://example.invalid/"}}
        ).encode(),
    )
    launches: list[list[str]] = []

    def popen(command: list[str]) -> Mock:
        launches.append(command)
        return Mock()

    monkeypatch.setattr(login.subprocess, "Popen", popen)
    monkeypatch.setattr(login, "wait_for", Mock())

    login.start_login()
    store_password, *navigation, complete = commands
    assert store_password == ["/usr/bin/x11vnc", "-storepasswd", "12345678", str(home / "vnc.pass")]
    assert complete == ["/app/.venv/bin/samsung-re-health", "auth-complete"]
    assert (home / "vnc.pass").stat().st_mode & 0o777 == 0o600
    if existing_callback:
        assert launches == []
        assert navigation == []
    else:
        vnc, _websocket, _browser = launches
        assert shlex.split(vnc[vnc.index("-afteraccept") + 1]) == [
            "/usr/bin/touch",
            str(home / "vnc-connected"),
        ]
        (navigate,) = navigation
        assert navigate[0] == str(browser)
        assert navigate[-1] == "https://example.invalid/"


def test_registry_reader_validates_saved_names(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"names": ["com.samsung.health.sleep"]}), encoding="utf-8")
    assert _read_registry(path) == {"com.samsung.health.sleep"}
    for invalid in ({}, {"names": ["not-a-manifest"]}, {"names": "not-a-list"}):
        path.write_text(json.dumps(invalid), encoding="utf-8")
        with pytest.raises(SourceError):
            _read_registry(path)


@pytest.mark.parametrize(
    "content",
    [
        b"\xff",
        b"{",
        b"{}",
        (
            b'{"userauth_token":"t","login_id":"l","device_id":"d",'
            b'"auth_server_url":"https://account.samsung.com:bad"}'
        ),
    ],
)
def test_doctor_reports_corrupt_master_state(tmp_path: Path, content: bytes) -> None:
    master = tmp_path / "master.json"
    master.write_bytes(content)
    master.chmod(0o600)
    config = HealthConfig(
        master_state_path=master,
        state_path=tmp_path / "state.json",
        cache_path=tmp_path / "cache.sqlite3",
    )
    with SamsungHealthLocalClient(config=config) as client:
        assert client.doctor()["master_state_valid"] is False

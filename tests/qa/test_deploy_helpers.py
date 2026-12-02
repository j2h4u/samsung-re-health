import json
import subprocess
from pathlib import Path

import pytest
from deploy import login
from deploy.metric_registry_sources import SourceError, _read_registry


def test_login_completes_existing_synthetic_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    callback = tmp_path / "callback"
    callback.touch()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("SAMSUNG_VNC_PASSWORD", "12345678")
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[0] == "x11vnc":
            (tmp_path / "vnc.pass").touch()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(login.subprocess, "run", run)
    monkeypatch.setattr(
        login.subprocess,
        "check_output",
        lambda _command: json.dumps({"data": {"redirect_file": str(callback)}}).encode(),
    )
    login.start_login()
    assert commands == [
        ["x11vnc", "-storepasswd", "12345678", str(tmp_path / "vnc.pass")],
        ["samsung-re-health", "auth-complete"],
    ]
    assert (tmp_path / "vnc.pass").stat().st_mode & 0o777 == 0o600


def test_registry_reader_validates_saved_names(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"names": ["com.samsung.health.sleep"]}), encoding="utf-8")
    assert _read_registry(path) == {"com.samsung.health.sleep"}
    for invalid in ({}, {"names": ["not-a-manifest"]}, {"names": "not-a-list"}):
        path.write_text(json.dumps(invalid), encoding="utf-8")
        with pytest.raises(SourceError):
            _read_registry(path)

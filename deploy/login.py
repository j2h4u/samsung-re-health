import json
import os
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from typing import cast

_PASSWORD_LENGTH = 8


def wait_for(path: Path, processes: list[subprocess.Popen], timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if any(process.poll() is not None for process in processes):
            raise SystemExit("A login service exited. See the container logs.")
        if time.monotonic() >= deadline:
            raise SystemExit("Login session timed out.")
        time.sleep(0.2)


def _response_field(payload: bytes, field: str) -> str:
    response = cast(object, json.loads(payload))
    if not isinstance(response, dict):
        raise ValueError("Invalid login response")
    data = cast(dict[str, object], response).get("data")
    if not isinstance(data, dict):
        raise ValueError("Invalid login response")
    value = cast(dict[str, object], data).get(field)
    if not isinstance(value, str):
        raise ValueError("Invalid login response")
    return value


def start_login() -> None:
    home = Path.home()
    password = os.environ["SAMSUNG_VNC_PASSWORD"]
    if len(password) != _PASSWORD_LENGTH or not password.isascii():
        raise SystemExit("Set SAMSUNG_VNC_PASSWORD to eight ASCII characters.")

    password_file = home / "vnc.pass"
    subprocess.run(  # noqa: S603 - Fixed service executables and explicit argument vectors.
        ["x11vnc", "-storepasswd", password, str(password_file)],  # noqa: S607 - Fixed service executables and explicit argument vectors.
        check=True,
        stdout=subprocess.DEVNULL,
    )
    password_file.chmod(0o600)
    callback = Path(
        _response_field(
            subprocess.check_output(
                ["samsung-re-health", "install-handler"],  # noqa: S607 - Fixed installed CLI.
            ),
            "redirect_file",
        )
    )
    if callback.is_file():
        subprocess.run(["samsung-re-health", "auth-complete"], check=True)  # noqa: S607 - Fixed service executables and explicit argument vectors.
        return
    connected = home / "vnc-connected"
    connected.unlink(missing_ok=True)
    browser = next(
        Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).glob("chromium-*/chrome-linux*/chrome")
    )
    browser_command = [
        str(browser),
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        f"--user-data-dir={home / 'profile'}",
    ]

    commands = [
        [
            "x11vnc",
            "-localhost",
            "-rfbport",
            "5900",
            "-rfbauth",
            str(password_file),
            "-forever",
            "-afteraccept",
            f"touch {connected}",
        ],
        [
            "websockify",
            "--web=/usr/share/novnc",
            "--ssl-only",
            "--cert=/tls/cert.pem",
            "--key=/tls/key.pem",
            "6080",
            "127.0.0.1:5900",
        ],
        [*browser_command, "about:blank"],
    ]
    with ExitStack() as stack:
        processes = []
        for command in commands:
            process = subprocess.Popen(command)  # noqa: S603 - Fixed service executables and explicit argument vectors.
            stack.callback(process.terminate)
            processes.append(process)
        wait_for(connected, processes, timeout=1800)
        login_url = _response_field(
            subprocess.check_output(
                ["samsung-re-health", "auth-start"],  # noqa: S607 - Fixed installed CLI.
            ),
            "login_url",
        )
        if subprocess.run([*browser_command, login_url], timeout=15).returncode:  # noqa: S603 - Fixed service executables and explicit argument vectors.
            raise SystemExit("Unable to open the Samsung sign-in page.")
        wait_for(callback, processes, timeout=900)
        subprocess.run(["samsung-re-health", "auth-complete"], check=True)  # noqa: S607 - Fixed service executables and explicit argument vectors.


if __name__ == "__main__":
    start_login()

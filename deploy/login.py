import json
import os
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path


def start_login() -> None:
    home = Path.home()
    password = os.environ["SAMSUNG_VNC_PASSWORD"]
    if len(password) != 8 or not password.isascii():
        raise SystemExit("Set SAMSUNG_VNC_PASSWORD to eight ASCII characters.")

    password_file = home / "vnc.pass"
    subprocess.run(
        ["x11vnc", "-storepasswd", password, str(password_file)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    password_file.chmod(0o600)
    subprocess.run(["samsung-re-health", "install-handler"], check=True, stdout=subprocess.DEVNULL)
    response = json.loads(subprocess.check_output(["samsung-re-health", "auth-start"]))
    login_url = response["data"]["login_url"]
    browser = next(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).glob("chromium-*/chrome-linux*/chrome"))

    commands = [
        ["x11vnc", "-localhost", "-rfbport", "5900", "-rfbauth", str(password_file), "-forever"],
        ["websockify", "--web=/usr/share/novnc", "6080", "127.0.0.1:5900"],
        [
            str(browser),
            "--no-sandbox",
            "--no-first-run",
            "--disable-dev-shm-usage",
            f"--user-data-dir={home / 'profile'}",
            login_url,
        ],
    ]
    with ExitStack() as stack:
        processes = []
        for command in commands:
            process = subprocess.Popen(command)
            stack.callback(process.terminate)
            processes.append(process)
        while all(process.poll() is None for process in processes):
            time.sleep(1)
        raise SystemExit("A login service exited. See the container logs.")


if __name__ == "__main__":
    start_login()

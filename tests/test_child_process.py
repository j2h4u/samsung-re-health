import signal
import subprocess
import sys
import time
from pathlib import Path

from samsung_health_cloud.child_process import JobProcess


def _ignore_term_with_child(pid_file: str) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(pid_file).write_text(str(child.pid))
    time.sleep(60)


def test_timeout_polls_without_blocking_and_kills_process_group(tmp_path: Path):
    pid_file = tmp_path / "child.pid"
    job = JobProcess(_ignore_term_with_child, (str(pid_file),), 0.4)
    job.start()
    try:
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pid_file.exists()
        while job.kill_at is None and time.monotonic() < deadline:
            start = time.monotonic()
            assert job.poll() is None
            assert time.monotonic() - start < 0.5
            time.sleep(0.02)
        assert job.kill_at is not None
        process = job.process
        assert process is not None and process.is_alive()
        job.kill_at = time.monotonic()
        assert job.poll() == "timeout"
        assert not process.is_alive()
        child_pid = int(pid_file.read_text())
        stat = Path(f"/proc/{child_pid}/stat")
        while True:
            try:
                state = stat.read_text().split()[2]
            except (FileNotFoundError, ProcessLookupError):
                break
            if state == "Z":
                break
            assert time.monotonic() < deadline, "child process survived the group kill"
            time.sleep(0.01)
    finally:
        job.close()

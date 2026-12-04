import queue
import subprocess
import sys

import pytest
from scripts.smoke_wheel_mcp import _recv_json, _require, _responses, _stop_process


def test_smoke_failure_is_active_in_optimized_python() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-O",
            "-c",
            "from scripts.smoke_wheel_mcp import _require; _require(False, 'bad response')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "bad response" in result.stderr


def test_cleanup_reaps_exited_process_with_broken_stdin() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _, reader = _responses(proc)
    proc.wait()
    assert proc.stdin is not None
    proc.stdin.write("pending data")
    _stop_process(proc, reader, terminate=False, timeout=1)
    assert proc.poll() is not None
    assert not reader.is_alive()


def test_smoke_failure_keeps_message() -> None:
    with pytest.raises(AssertionError, match="bad response"):
        _require(False, "bad response")


def test_response_rejects_non_object_json() -> None:
    responses: queue.Queue[str | None] = queue.Queue()
    responses.put("[]")
    with pytest.raises(ValueError, match="JSON object"):
        _recv_json(responses)

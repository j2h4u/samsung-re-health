import subprocess
import sys

import pytest
from scripts.smoke_wheel_mcp import _recv_json, _responses


def test_receive_preserves_multiple_responses():
    proc = subprocess.Popen(
        [sys.executable, "-c", "print('{\"id\": 1}'); print('{\"id\": 2}')"],
        stdout=subprocess.PIPE,
        text=True,
    )
    stdout = proc.stdout
    assert stdout is not None
    responses, reader = _responses(proc)
    try:
        first = _recv_json(responses)
        second = _recv_json(responses)
        assert first == {"id": 1}
        assert second == {"id": 2}
        with pytest.raises(EOFError):
            _recv_json(responses)
    finally:
        proc.wait()
        reader.join()
        stdout.close()


def test_receive_times_out_on_partial_response():
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time; sys.stdout.write('{'); sys.stdout.flush(); time.sleep(5)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    stdout = proc.stdout
    assert stdout is not None
    responses, reader = _responses(proc)
    try:
        with pytest.raises(TimeoutError):
            _recv_json(responses, timeout=0.1)
    finally:
        proc.terminate()
        proc.wait()
        reader.join()
        stdout.close()


def test_receive_reports_closed_stdout():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.PIPE, text=True)
    stdout = proc.stdout
    assert stdout is not None
    responses, reader = _responses(proc)
    try:
        with pytest.raises(EOFError):
            _recv_json(responses)
    finally:
        proc.wait()
        reader.join()
        stdout.close()

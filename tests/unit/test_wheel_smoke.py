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
    try:
        responses = _responses(proc)
        assert _recv_json(responses) == {"id": 1}
        assert _recv_json(responses) == {"id": 2}
        with pytest.raises(EOFError):
            _recv_json(responses)
    finally:
        proc.wait()
        proc.stdout.close()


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
    try:
        with pytest.raises(TimeoutError):
            _recv_json(_responses(proc), timeout=0.1)
    finally:
        proc.terminate()
        proc.wait()
        proc.stdout.close()


def test_receive_reports_closed_stdout():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.PIPE, text=True)
    try:
        with pytest.raises(EOFError):
            _recv_json(_responses(proc))
    finally:
        proc.wait()
        proc.stdout.close()

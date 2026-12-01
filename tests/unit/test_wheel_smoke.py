import subprocess
import sys

import pytest

from scripts.smoke_wheel_mcp import _recv_json


def test_receive_times_out_on_partial_response():
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time; sys.stdout.write('{'); sys.stdout.flush(); time.sleep(5)",
        ],
        stdout=subprocess.PIPE,
    )
    try:
        with pytest.raises(TimeoutError):
            _recv_json(proc, timeout=0.1)
    finally:
        proc.terminate()
        proc.wait()
        proc.stdout.close()


def test_receive_reports_closed_stdout():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.PIPE)
    try:
        with pytest.raises(EOFError):
            _recv_json(proc)
    finally:
        proc.wait()
        proc.stdout.close()

from __future__ import annotations

import ctypes
import multiprocessing
import os
import signal
import time
from collections.abc import Callable
from multiprocessing.process import BaseProcess
from typing import Protocol, cast


class _Connection(Protocol):
    def send(self, _obj: object, /) -> None: ...
    def recv(self) -> object: ...
    def poll(self, timeout: float = 0.0) -> bool: ...
    def close(self) -> None: ...


def _child(
    target: Callable[..., object], args: tuple[object, ...], sender: _Connection, parent: int
) -> None:
    os.setsid()
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL) != 0 or os.getppid() != parent:
        os._exit(1)
    try:
        sender.send(target(*args))
    except Exception:  # noqa: BLE001 - Report arbitrary job failures without private data.
        sender.send("error")
    finally:
        sender.close()


class JobProcess:
    def __init__(
        self, target: Callable[..., object], args: tuple[object, ...], timeout: float
    ) -> None:
        self.target = target
        self.args = args
        self.timeout = timeout
        self.process: BaseProcess | None = None
        self.receiver: _Connection | None = None
        self.started: float | None = None
        self.kill_at: float | None = None
        self.finished = False

    def start(self) -> None:
        context = multiprocessing.get_context("spawn")
        self.receiver, sender = context.Pipe(duplex=False)
        self.process = context.Process(
            target=_child, args=(self.target, self.args, sender, os.getpid())
        )
        try:
            self.process.start()
        except BaseException:
            cast(_Connection, self.receiver).close()
            self.process = None
            self.receiver = None
            raise
        finally:
            sender.close()
        self.started = time.monotonic()

    def _signal(self, sig: int) -> None:
        process = cast(BaseProcess, self.process)
        pid = cast(int, process.pid)
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            if process.is_alive():
                os.kill(pid, sig)

    def poll(self) -> object:
        process = cast(BaseProcess, self.process)
        receiver = cast(_Connection, self.receiver)
        started = cast(float, self.started)
        now = time.monotonic()
        if self.kill_at is None:
            if process.is_alive() and now < started + self.timeout:
                return None
            if process.is_alive():
                self._signal(signal.SIGTERM)
                self.kill_at = now + 5
                return None
        if self.kill_at is not None:
            if now < self.kill_at and process.is_alive():
                return None
            self._signal(signal.SIGKILL)
            process.join()
            receiver.close()
            self.finished = True
            return "timeout"
        process.join()
        try:
            return cast(object, receiver.recv()) if receiver.poll() else "error"
        except EOFError:
            return "error"
        finally:
            receiver.close()
            self.finished = True

    def close(self) -> None:
        if self.process is None or self.finished:
            return
        self._signal(signal.SIGKILL)
        self.process.join()
        cast(_Connection, self.receiver).close()
        self.finished = True

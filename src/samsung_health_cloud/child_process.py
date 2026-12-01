from __future__ import annotations

import ctypes
import multiprocessing
import os
import signal
import time


def _child(target, args, sender, parent):
    os.setsid()
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL) != 0 or os.getppid() != parent:
        os._exit(1)
    try:
        sender.send(target(*args))
    except Exception:  # noqa: BLE001 - do not expose private data in the status
        sender.send("error")
    finally:
        sender.close()


class JobProcess:
    def __init__(self, target, args, timeout):
        self.target = target
        self.args = args
        self.timeout = timeout
        self.process = None
        self.receiver = None
        self.started = None
        self.kill_at = None
        self.finished = False

    def start(self):
        context = multiprocessing.get_context("spawn")
        self.receiver, sender = context.Pipe(duplex=False)
        self.process = context.Process(
            target=_child, args=(self.target, self.args, sender, os.getpid())
        )
        try:
            self.process.start()
        except BaseException:
            self.receiver.close()
            self.process = None
            self.receiver = None
            raise
        finally:
            sender.close()
        self.started = time.monotonic()

    def _signal(self, sig):
        try:
            os.killpg(self.process.pid, sig)
        except ProcessLookupError:
            if self.process.is_alive():
                os.kill(self.process.pid, sig)

    def poll(self):
        now = time.monotonic()
        if self.kill_at is None:
            if self.process.is_alive() and now < self.started + self.timeout:
                return None
            if self.process.is_alive():
                self._signal(signal.SIGTERM)
                self.kill_at = now + 5
                return None
        if self.kill_at is not None:
            if now < self.kill_at and self.process.is_alive():
                return None
            self._signal(signal.SIGKILL)
            self.process.join()
            self.receiver.close()
            self.finished = True
            return "timeout"
        self.process.join()
        try:
            return self.receiver.recv() if self.receiver.poll() else "error"
        except EOFError:
            return "error"
        finally:
            self.receiver.close()
            self.finished = True

    def close(self):
        if self.process is None or self.finished:
            return
        self._signal(signal.SIGKILL)
        self.process.join()
        self.receiver.close()
        self.finished = True

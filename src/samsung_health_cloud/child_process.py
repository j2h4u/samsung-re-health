from __future__ import annotations

import ctypes
import multiprocessing
import os
import signal
import time


def _child(target, args, sender, parent):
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

    def start(self):
        context = multiprocessing.get_context("spawn")
        self.receiver, sender = context.Pipe(duplex=False)
        self.process = context.Process(target=_child, args=(self.target, self.args, sender, os.getpid()))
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

    def poll(self):
        if self.process.is_alive() and time.monotonic() - self.started < self.timeout:
            return None
        timed_out = self.process.is_alive()
        if timed_out:
            self.process.terminate()
            self.process.join(5)
            if self.process.is_alive():
                self.process.kill()
        self.process.join()
        try:
            return "timeout" if timed_out else (self.receiver.recv() if self.receiver.poll() else "error")
        except EOFError:
            return "error"
        finally:
            self.receiver.close()

    def close(self):
        if self.process is None:
            return
        if self.process.is_alive():
            self.process.kill()
        self.process.join()
        self.receiver.close()

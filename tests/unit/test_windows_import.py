import importlib
import sys

import pytest

from samsung_health_cloud import cli, exporter, file_lock


def test_windows_import_simulation(monkeypatch: pytest.MonkeyPatch):
    modules = (file_lock, exporter, cli)
    try:
        with monkeypatch.context() as windows:
            windows.setattr(sys, "platform", "win32")
            windows.setitem(sys.modules, "fcntl", None)
            for module in modules:
                importlib.reload(module)
            assert file_lock.fcntl is None
    finally:
        # Restore the native locking backend before other tests use it.
        for module in modules:
            importlib.reload(module)

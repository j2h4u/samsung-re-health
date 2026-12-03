import argparse
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Callable, cast

import pytest

from samsung_health_cloud import ops_journal as journal


@pytest.mark.parametrize(
    "value", ["2020-01-01Z", "2020-01-01T00:00:00Z", "2020-01-01T01:00:00+01:00"]
)
def test_timestamp_accepts_utc_forms(value: str) -> None:
    assert journal._timestamp(value) == "2020-01-01T00:00:00+00:00"


def test_timestamp_rejects_embedded_z() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        journal._timestamp("2020-01-01Z12:00:00")


def _append_many(count: int) -> None:
    for _ in range(count):
        journal.emit("sync", "started")


def test_disabled_and_unsafe_fields(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SAMSUNG_HEALTH_JOURNAL_PATH", raising=False)
    journal.emit("sync", "started")
    assert not journal.configured()
    path = tmp_path / "journal.db"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(path))
    for fields in (
        {"payload": "secret"},
        {"tool": "https://secret"},
        {"manifest_id": "secret"},
        {"error_kind": "secret message"},
        {"documents_received": True},
    ):
        cast(Callable[..., None], journal.emit)("sync", "started", **fields)
    assert not path.exists()
    journal.emit(
        "sync", "finished", run_id=journal.new_run_id(), outcome="ok", documents_received=2
    )
    assert b"secret" not in path.read_bytes()


def test_retention_and_search(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    path = tmp_path / "journal.db"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(path))
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_MAX_ROWS", "2")
    journal.emit("sync", "started")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE events SET timestamp = ?",
            ((datetime.now(UTC) - timedelta(days=15)).isoformat(),),
        )
    journal.emit("mcp", "tool_call", tool="status", duration_ms=21, outcome="ok")
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    journal.emit("sync", "finished")
    journal.emit("mcp", "tool_call", tool="types", duration_ms=5, outcome="ok")
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    monkeypatch.setattr(
        sys,
        "argv",
        ["ops_journal", "--component", "mcp", "--tool", "types", "--min-duration-ms", "5"],
    )
    assert journal.main() == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 1 and rows[0]["tool"] == "types"


def test_multiple_processes_share_journal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "journal.db"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(path))
    journal.emit("sync", "started")
    with ProcessPoolExecutor(max_workers=4) as pool:
        list(pool.map(_append_many, [10] * 4))
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] > 1


def test_cli_empty_when_unconfigured():
    env = os.environ.copy()
    env.pop("SAMSUNG_HEALTH_JOURNAL_PATH", None)
    result = subprocess.run(
        [sys.executable, "-m", "samsung_health_cloud.ops_journal"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""


def test_shealth_manifest_is_recorded(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "journal.db"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(path))
    journal.emit(
        "sync", "stream_finished", manifest_id="com.samsung.shealth.sleep", documents_pruned=1
    )
    with closing(sqlite3.connect(path)) as db, db:
        row = cast(object, db.execute("SELECT fields FROM events").fetchone())
        assert isinstance(row, tuple) and isinstance(row[0], str)
        fields = cast(object, json.loads(row[0]))
    assert fields == {"manifest_id": "com.samsung.shealth.sleep", "documents_pruned": 1}

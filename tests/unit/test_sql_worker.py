import pathlib
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from samsung_health_cloud import sql_worker
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.exceptions import UsageError
from samsung_health_cloud.sql_worker import run_query_worker


@pytest.mark.parametrize(
    ("platform", "error", "sqlite_available"),
    [
        ("linux", None, True),
        ("darwin", ValueError("address space already larger"), True),
        ("linux", ValueError("address space limit rejected"), False),
    ],
)
def test_worker_memory_limits(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    error: ValueError | None,
    sqlite_available: bool,
) -> None:
    setrlimit = Mock(side_effect=error)
    resource = SimpleNamespace(
        RLIMIT_AS=9,
        RLIM_INFINITY=-1,
        getrlimit=lambda _kind: (-1, 256 * 1024 * 1024),
        setrlimit=setrlimit,
    )
    execute = Mock()
    monkeypatch.setitem(sys.modules, "resource", resource)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(
        sql_worker,
        "sqlite3",
        SimpleNamespace(connect=lambda _path: SimpleNamespace(execute=execute)),
    )

    if sqlite_available:
        sql_worker._limit_memory()
        execute.assert_called_once_with("PRAGMA hard_heap_limit=100663296")
    else:
        with pytest.raises(ValueError, match="address space limit rejected"):
            sql_worker._limit_memory()
        execute.assert_not_called()
    setrlimit.assert_called_once_with(9, (256 * 1024 * 1024, 256 * 1024 * 1024))


def test_memory_limit_and_subsequent_query(tmp_path: pathlib.Path):
    # Exercise the same process-local SQLite limit used by the actual worker.
    code = """
import sqlite3
from samsung_health_cloud.sql_worker import _limit_memory
limit = _limit_memory()
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE t (x BLOB)")
try:
    for _ in range(256):
        db.execute("INSERT INTO t VALUES (randomblob(1048576))")
except (MemoryError, sqlite3.Error):
    print("limited")
else:
    raise AssertionError("SQLite heap limit was not enforced")
finally:
    db.close()
"""
    process = subprocess.run(  # noqa: S603 - Run the local SQLite heap-limit probe in a child.
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=12, check=False
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout == "limited\n"

    path = tmp_path / "health.sqlite3"
    cache = HealthCache(path)
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES ('com.samsung.shealth.stress', 1, 1, '')")
    config = HealthConfig(cache_path=path)
    result = run_query_worker(
        config,
        sql="SELECT count(*) AS n FROM stress_points",
        tables=["stress_points"],
        since="2023-01-01",
        until="2023-01-02",
    )
    assert result["rows"] == [[0]]


def test_input_is_validated_before_starting_worker(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("worker started")

    monkeypatch.setattr(subprocess, "run", forbidden)
    with pytest.raises(UsageError):
        run_query_worker(
            HealthConfig(cache_path=tmp_path / "health.sqlite3"),
            sql="x" * 4097,
            tables=["stress_points"],
            since="2023-01-01",
            until="2023-01-02",
        )

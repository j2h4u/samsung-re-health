import pathlib
import subprocess
import sys
from contextlib import closing

import pytest

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.config import HealthConfig
from samsung_health_cloud.exceptions import UsageError
from samsung_health_cloud.sql_worker import run_query_worker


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

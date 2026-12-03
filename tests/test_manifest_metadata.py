import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from deploy.manifest_metadata import read_manifest_names


def test_catalog_projection_uses_only_metadata_and_never_creates_cache(tmp_path: Path) -> None:
    cache = tmp_path / "private cache.sqlite"
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute(
            "CREATE TABLE manifests (manifest_id, schema_revision, manifest_version, push_id)"
        )
        db.execute("INSERT INTO manifests VALUES ('com.samsung.health.sleep', 2, 1, 'secret')")
        db.execute("CREATE TABLE documents (private_record)")
        db.execute("INSERT INTO documents VALUES ('private health data')")
    script = Path(__file__).parents[1] / "deploy" / "manifest_metadata.py"
    # S603: test launches the fixed local metadata script with a temporary database path.
    result = subprocess.run(  # noqa: S603
        ["/usr/bin/python3", str(script), str(cache)], capture_output=True, text=True
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == [
        {"manifest_id": "com.samsung.health.sleep", "schema_revision": 2, "manifest_version": 1}
    ]
    assert read_manifest_names(cache) == ["com.samsung.health.sleep"]
    missing = tmp_path / "missing.sqlite"
    # S603: test launches the same fixed script against a temporary missing database path.
    result = subprocess.run(  # noqa: S603
        ["/usr/bin/python3", str(script), str(missing)], capture_output=True, text=True
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "invalid cache source\n"
    assert not missing.exists()

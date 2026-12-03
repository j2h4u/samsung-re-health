import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from deploy.manifest_metadata import main, read_manifest_names


def test_catalog_projection_uses_only_metadata_and_never_creates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = tmp_path / "private cache.sqlite"
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute(
            "CREATE TABLE manifests (manifest_id, schema_revision, manifest_version, push_id)"
        )
        db.execute("INSERT INTO manifests VALUES ('com.samsung.health.sleep', 2, 1, 'secret')")
        db.execute("CREATE TABLE documents (private_record)")
        db.execute("INSERT INTO documents VALUES ('private health data')")
    monkeypatch.setattr(sys, "argv", ["manifest_metadata.py", str(cache)])
    assert main() == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == [
        {"manifest_id": "com.samsung.health.sleep", "schema_revision": 2, "manifest_version": 1}
    ]
    assert read_manifest_names(cache) == ["com.samsung.health.sleep"]
    missing = tmp_path / "missing.sqlite"

    monkeypatch.setattr(sys, "argv", ["manifest_metadata.py", str(missing)])
    assert main() == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid cache source\n"
    assert not missing.exists()

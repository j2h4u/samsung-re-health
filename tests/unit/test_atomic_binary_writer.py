import os
from pathlib import Path

import pytest

from samsung_health_cloud.catalog import CatalogStore
from samsung_health_cloud.exceptions import SamsungHealthCloudError
from samsung_health_cloud.exporter import JsonlExporter
from samsung_health_cloud.file_lock import atomic_binary_writer


def test_atomic_writer_preserves_previous_file_on_error(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_bytes(b"old")

    with pytest.raises(RuntimeError), atomic_binary_writer(path) as stream:
        stream.write(b"new")
        assert path.read_bytes() == b"old"
        raise RuntimeError("interrupted")

    assert path.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [path]


def test_atomic_writer_publishes_private_file(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    with atomic_binary_writer(path) as stream:
        stream.write(b"new")
        assert not path.exists()

    assert path.read_bytes() == b"new"
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_export_rejects_symlink_while_catalog_replaces_it(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"original")
    link = tmp_path / "link"
    link.symlink_to(target)

    with pytest.raises(SamsungHealthCloudError, match="symlink"):
        JsonlExporter._atomic_write(link, b"export")
    assert target.read_bytes() == b"original"

    CatalogStore(link).save([])
    assert not link.is_symlink()
    assert target.read_bytes() == b"original"
    assert link.read_text(encoding="utf-8") == '{\n  "manifests": []\n}\n'

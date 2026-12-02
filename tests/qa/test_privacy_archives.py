import io
import tarfile
import zipfile
from pathlib import Path

from scripts.verify_privacy import scan_archives


def test_archive_rules_and_content(tmp_path: Path) -> None:
    forbidden = b"".join((b"char", b"les@"))
    with tarfile.open(tmp_path / "package.tar.gz", "w:gz") as archive:
        for name, content in (("pkg/.skills/doc.md", b"ok"), ("pkg/secret.txt", forbidden)):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    with zipfile.ZipFile(tmp_path / "package.whl", "w") as archive:
        archive.writestr(".skills/doc.md", "ok")
        archive.writestr("pkg/.git/config", "")
        archive.writestr("pkg/data.db", "")
        archive.writestr("pkg/secret.txt", forbidden)

    violations = scan_archives(tmp_path)
    assert len(violations) == 5
    assert sum("forbidden string pattern" in item for item in violations) == 2
    assert any("must NOT include" in item for item in violations)
    assert any("internal directory" in item for item in violations)
    assert any("forbidden file" in item for item in violations)


def test_corrupt_archives_fail_closed(tmp_path: Path) -> None:
    (tmp_path / "broken.tar.gz").write_bytes(b"not a tar archive")
    (tmp_path / "broken.whl").write_bytes(b"not a zip archive")
    violations = scan_archives(tmp_path)
    assert len(violations) == 2
    assert any("Failed to inspect sdist" in item for item in violations)
    assert any("Failed to inspect wheel" in item for item in violations)

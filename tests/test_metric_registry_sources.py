import json
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import deploy.metric_registry_sources as registry_sources
import pytest
from deploy.metric_registry_sources import SourceError, discover


def _write_apk(path: Path, *xml_files: tuple[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as apk:
        for member, content in xml_files:
            apk.writestr(member, content)


def test_discovers_valid_names_from_local_sources_and_sorts_unique(tmp_path: Path) -> None:
    cache = tmp_path / "cache.sqlite"
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute("CREATE TABLE manifests (manifest_id TEXT)")
        db.executemany(
            "INSERT INTO manifests VALUES (?)",
            [("com.samsung.health.sleep",), ("not.a.manifest",)],
        )

    archives = tmp_path / "archives"
    archives.mkdir()
    with zipfile.ZipFile(archives / "samsunghealth_export.zip", "w") as archive:
        archive.writestr("com.samsung.health.steps.20260508123456.csv", "private health data")
        archive.writestr("com.samsung.other.steps.20260508123456.csv", "ignored")
        archive.writestr("com.samsung.health.bad-name.20260508123456.csv", "ignored")
        archive.writestr("com.samsung.health.no_date.csv", "ignored")

    sources = tmp_path / "sources"
    sources.mkdir()
    _write_apk(
        sources / "health.apk",
        ("assets/datamanifest/a.xml", '<manifest id="com.samsung.health.steps"/>'),
        ("assets/ignored.xml", '<manifest id="com.samsung.health.ignored"/>'),
    )
    (sources / "previous.txt").write_text(
        "com.samsung.health.sleep\ncom.samsung.shealth.food_intake\n", encoding="utf-8"
    )

    assert discover(cache, archives, sources) == [
        "com.samsung.health.sleep",
        "com.samsung.health.steps",
        "com.samsung.shealth.food_intake",
    ]


def test_archive_discovery_uses_central_directory_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archives = tmp_path / "archives"
    archives.mkdir()
    with zipfile.ZipFile(archives / "samsunghealth_export.zip", "w") as archive:
        archive.writestr("com.samsung.health.steps.20260508123456.csv", "health rows")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("archive member data must not be opened")

    monkeypatch.setattr(zipfile.ZipFile, "open", forbidden)
    assert discover(tmp_path / "absent.sqlite", archives, tmp_path / "absent-source") == [
        "com.samsung.health.steps"
    ]


def test_archive_with_many_unrelated_members_stays_within_export_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry_sources, "_MAX_ARCHIVE_MEMBERS", 6)
    archives = tmp_path / "archives"
    archives.mkdir()
    with zipfile.ZipFile(archives / "samsunghealth_export.zip", "w") as archive:
        for index in range(5):
            archive.writestr(f"unrelated/{index}.txt", "ignored")
        archive.writestr("com.samsung.health.steps.20260508123456.csv", "not read")

    assert discover(tmp_path / "absent.sqlite", archives, tmp_path / "absent-source") == [
        "com.samsung.health.steps"
    ]


def test_invalid_curated_line_fails_without_echoing_path_or_line(tmp_path: Path) -> None:
    source_dir = tmp_path / "private source name"
    source_dir.mkdir()
    (source_dir / "previous.txt").write_text("com.samsung.health.good\nprivate-account-id\n")

    with pytest.raises(SourceError, match="invalid source directory"):
        discover(tmp_path / "missing.sqlite", tmp_path / "missing-archives", source_dir)


@pytest.mark.parametrize(
    "xml",
    [
        '<!DOCTYPE manifest [<!ENTITY x "expanded">]><manifest id="com.samsung.health.x">&x;</manifest>',
        '<manifest id="invalid"/>',
    ],
)
def test_apk_rejects_entities_and_invalid_root_ids(tmp_path: Path, xml: str) -> None:
    sources = tmp_path / "sources"
    sources.mkdir()
    _write_apk(sources / "bad.apk", ("assets/datamanifest/manifest.xml", xml))

    with pytest.raises(SourceError):
        discover(tmp_path / "missing.sqlite", tmp_path / "missing-archives", sources)


def test_apk_enforces_aggregate_manifest_xml_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry_sources, "_MAX_XML_BYTES", 64)
    sources = tmp_path / "sources"
    sources.mkdir()
    _write_apk(
        sources / "large.apk",
        ("assets/datamanifest/a.xml", '<manifest id="com.samsung.health.a"/>'),
        ("assets/datamanifest/b.xml", '<manifest id="com.samsung.health.b"/>'),
    )

    with pytest.raises(SourceError):
        discover(tmp_path / "missing.sqlite", tmp_path / "missing-archives", sources)


def test_existing_invalid_cache_is_a_sanitized_error(tmp_path: Path) -> None:
    cache = tmp_path / "private.sqlite"
    cache.write_text("not a database")
    with pytest.raises(SourceError, match="invalid cache source") as error:
        discover(cache, tmp_path / "missing-archives", tmp_path / "missing-source")
    assert "private.sqlite" not in str(error.value)


def test_cli_emits_json_names_without_opening_exports(tmp_path: Path) -> None:
    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    (source_dir / "names.txt").write_text("com.samsung.health.steps\n")
    for extension in ("zip", "7z"):
        (tmp_path / f"samsunghealth_export.{extension}").write_text("invalid archive")
    script = Path(__file__).parents[1] / "deploy" / "metric_registry_sources.py"
    # S603: fixed Python entry point receives only controlled temporary fixture paths.
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(script),
            "--cache",
            str(tmp_path / "missing.sqlite"),
            "--source-dir",
            str(source_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert json.loads(result.stdout) == ["com.samsung.health.steps"]
    assert result.stderr == ""


def test_7z_archive_names_only_and_member_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    binary = shutil.which("7zz") or shutil.which("7za")
    if not binary:
        pytest.skip("7zip is not installed")
    source = tmp_path / "com.samsung.health.steps.20260508123456.csv"
    source.write_text("private rows")
    archives = tmp_path / "archives"
    archives.mkdir()
    # S603: archive utility is discovered from PATH and operates on this temporary fixture.
    subprocess.run(  # noqa: S603
        [binary, "a", str(archives / "samsunghealth_export.7z"), str(source)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    source.unlink()
    assert discover(tmp_path / "none", archives, tmp_path / "none") == ["com.samsung.health.steps"]
    monkeypatch.setattr(registry_sources, "_MAX_ARCHIVE_MEMBERS", 0)
    with pytest.raises(SourceError, match="invalid archive source"):
        discover(tmp_path / "none", archives, tmp_path / "none")


def test_7z_failure_is_sanitized(tmp_path: Path) -> None:
    archives = tmp_path / "archives"
    archives.mkdir()
    (archives / "samsunghealth_private.7z").write_text("private content")
    with pytest.raises(SourceError, match="invalid archive source") as error:
        discover(tmp_path / "none", archives, tmp_path / "none")
    assert "private" not in str(error.value)


def test_report_compares_one_selected_export_and_marks_account_unverified(tmp_path: Path) -> None:
    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    _write_apk(
        source_dir / "test.apk",
        ("assets/datamanifest/a.xml", '<manifest id="com.samsung.health.a"/>'),
    )
    (source_dir / "names.txt").write_text("com.samsung.health.b\n")
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"names": ["com.samsung.health.b"]}))
    selected = tmp_path / "selected.zip"
    with zipfile.ZipFile(selected, "w") as archive:
        archive.writestr("com.samsung.health.steps.20260508123456.csv", "placeholder")
    (tmp_path / "samsunghealth_other.7z").write_text("invalid archive")
    # S603: fixed Python entry point receives controlled temporary source paths.
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(Path(registry_sources.__file__)),
            "--cache",
            str(tmp_path / "none"),
            "--archive",
            str(selected),
            "--source-dir",
            str(source_dir),
            "--report-against",
            str(registry),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "missing_from_registry": {
            "cache": [],
            "apk": ["com.samsung.health.a"],
            "archive": ["com.samsung.health.steps"],
            "name_lists": [],
        },
        "account_presence": "unverified",
    }

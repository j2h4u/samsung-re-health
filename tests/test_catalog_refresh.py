import json
import pathlib
import zipfile
from typing import cast

import httpx
import pytest

from samsung_health_cloud import catalog_refresh

A = "com.samsung.health.exercise"
B = "com.samsung.health.extra"
# S105: synthetic authorization value is confined to the MockTransport fixture.
SECRET = "synthetic-authorization"  # noqa: S105
CatalogRow = dict[str, object]


def prepare(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[CatalogRow],
    *,
    apk: bool = False,
    fail_extra: bool = False,
) -> tuple[pathlib.Path, pathlib.Path, list[str]]:
    active = tmp_path / "active.json"
    output = tmp_path / "candidate.json"
    active.write_text(
        json.dumps(
            {
                "manifests": [
                    {
                        "manifest_id": A,
                        "schema_revision": 17,
                        "manifest_version": 1,
                        "push_id": "original",
                    }
                ]
            }
        )
    )
    monkeypatch.setenv("SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION", SECRET)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["authorization"] == SECRET
        requested = cast(
            list[str], cast(dict[str, object], json.loads(request.content))["manifest_ids"]
        )
        if requested == [B]:
            if fail_extra:
                return httpx.Response(500)
            return httpx.Response(
                200,
                json={
                    "list": [
                        {
                            "manifest_id": B,
                            "manifest_cn": 0,
                            "manifest_ver": 2,
                            "push_id": "new",
                            "parent": A,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"list": rows})

    real_client = httpx.Client
    monkeypatch.setattr(
        catalog_refresh.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    args = ["--active", str(active), "--output", str(output)]
    if apk:
        apk_path = tmp_path / "test.apk"
        with zipfile.ZipFile(apk_path, "w") as archive:
            archive.writestr(
                "assets/datamanifest/extra.xml",
                f'<manifest xmlns="http://schemas.samsung.com/2014/10/iot" id="{B}" version="1"/>',
            )
        args += ["--apk", str(apk_path)]
    return active, output, args


def test_candidate_and_report_keep_active_routing_and_extra_separate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    active, output, args = prepare(
        tmp_path,
        monkeypatch,
        [{"manifest_id": A, "manifest_cn": 36, "manifest_ver": 2, "push_id": "changed"}],
        apk=True,
    )
    before = active.read_bytes()
    assert catalog_refresh.main(args) == 0
    report = cast(dict[str, object], json.loads(capsys.readouterr().out))
    active_report = cast(list[dict[str, object]], report["active"])
    extra = cast(list[dict[str, object]], report["extra"])
    assert (active_report[0]["on_disk_revision"], active_report[0]["resolved_revision"]) == (
        17,
        36,
    )
    assert cast(dict[str, object], extra[0]["manifest"])["parent"] == A
    assert cast(dict[str, object], json.loads(output.read_text()))["manifests"] == [
        {"manifest_id": A, "schema_revision": 36, "manifest_version": 2, "push_id": "original"}
    ]
    assert active.read_bytes() == before


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [
            {"manifest_id": A, "manifest_cn": 1, "manifest_ver": 1, "push_id": "x"},
            {"manifest_id": A, "manifest_cn": 2, "manifest_ver": 1, "push_id": "x"},
        ],
    ],
)
def test_incomplete_active_never_creates_candidate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rows: list[CatalogRow],
):
    active, output, args = prepare(tmp_path, monkeypatch, rows)
    before = active.read_bytes()
    assert catalog_refresh.main(args) == 1
    report = cast(dict[str, object], json.loads(capsys.readouterr().out))
    active_report = cast(list[dict[str, object]], report["active"])
    assert active_report[0]["status"] in {"missing", "conflicting"}
    assert not output.exists() and active.read_bytes() == before


def test_extra_failure_does_not_block_active(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    _, output, args = prepare(
        tmp_path,
        monkeypatch,
        [{"manifest_id": A, "manifest_cn": 36, "manifest_ver": 1, "push_id": "x"}],
        apk=True,
        fail_extra=True,
    )
    assert catalog_refresh.main(args) == 0
    assert output.exists()
    assert json.loads(capsys.readouterr().out)["errors"]


def test_output_never_overwrites_existing_or_active(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    active, output, args = prepare(tmp_path, monkeypatch, [])
    output.write_text("keep")
    assert catalog_refresh.main(args) == 1
    assert output.read_text() == "keep"
    args[3] = str(active)
    assert catalog_refresh.main(args) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["candidate_written"] is False


def test_apk_invalid_xml_isolated(tmp_path: pathlib.Path):
    path = tmp_path / "test.apk"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "assets/datamanifest/test.xml",
            '<!DOCTYPE manifest [<!ENTITY x "x">]><manifest id="&x;"/>',
        )
    with pytest.raises(catalog_refresh.SamsungHealthCloudError):
        catalog_refresh._apk_names(path)


@pytest.mark.parametrize("failure", ["fsync", "link"])
def test_failed_publication_leaves_no_partial_output_or_temporary_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str
):
    output = tmp_path / "candidate.json"
    if failure == "link":
        output.write_text("existing")
    else:

        def fail_fsync(_fd: int) -> None:
            raise OSError("synthetic failure")

        monkeypatch.setattr(catalog_refresh.os, "fsync", fail_fsync)
    with pytest.raises(catalog_refresh.SamsungHealthCloudError):
        catalog_refresh._write_new(output, [catalog_refresh.ManifestInfo(A, 1, 1)])
    assert sorted(path.name for path in tmp_path.iterdir()) == (
        ["candidate.json"] if failure == "link" else []
    )
    if failure == "link":
        assert output.read_text() == "existing"

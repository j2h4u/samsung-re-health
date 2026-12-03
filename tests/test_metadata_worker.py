import json
import pathlib
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from typing import cast

import httpx
import pytest
from deploy import metadata_worker

from samsung_health_cloud.child_process import JobProcess
from samsung_health_cloud.schedule_store import ScheduleStore


def _block():
    time.sleep(30)
    return "success"


def test_deadline_terminates_child():
    process = JobProcess(_block, (), 0.1)
    process.start()
    end = time.monotonic() + 5
    outcome: object | None = None
    while outcome is None and time.monotonic() < end:
        outcome = process.poll()
        time.sleep(0.02)
    assert outcome == "timeout"
    assert process.process is not None
    assert not process.process.is_alive()


def test_combined_schedule_reuses_registry_slot_and_ignores_catalog_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    started: list[float] = []

    class Process:
        def __init__(
            self, _target: Callable[..., object], _args: tuple[object, ...], timeout: float
        ) -> None:
            started.append(timeout)

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return "error"

        def close(self) -> None:
            pass

    monkeypatch.setattr(metadata_worker, "JobProcess", Process)
    database = tmp_path / "schedule.db"
    args = (
        database,
        tmp_path / "cache",
        tmp_path / "sources",
        tmp_path / "auth",
        tmp_path / "registry",
    )
    previous_slot = datetime(2026, 11, 30, 22, 5, tzinfo=UTC)
    for job in ("catalog", "registry"):
        ScheduleStore(database, job).admit(previous_slot, previous_slot)

    worker = metadata_worker.MetadataWorker(*args)
    now = datetime(2026, 12, 1, 22, 5, tzinfo=UTC)
    worker.tick(now)
    worker.tick(now)
    status = worker.store.status()
    assert status.latest is not None and status.latest.outcome == "error"
    assert status.handled_slot == now
    worker.close()

    restarted = metadata_worker.MetadataWorker(*args)
    restarted.tick(datetime(2026, 12, 1, 22, 10, tzinfo=UTC))
    assert started == [300]
    restarted.tick(datetime(2026, 12, 2, 22, 5, tzinfo=UTC))
    assert started == [300, 300]


def _prepare_worker_metadata(
    tmp_path: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path, dict[str, object]]:
    active = "com.samsung.health.active"
    new = "com.samsung.health.new"
    cached = "com.samsung.health.cached"
    cache = tmp_path / "health.sqlite3"
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute(
            "CREATE TABLE manifests (manifest_id, schema_revision, manifest_version, push_id)"
        )
        db.execute("INSERT INTO manifests VALUES (?, 1, 1, 'private')", (active,))
        db.execute("CREATE TABLE documents (private_record)")
        db.execute("INSERT INTO documents VALUES ('private health data')")
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "names.txt").write_text(new + "\n")

    auth = tmp_path / "auth.env"
    auth.write_text('SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION="synthetic"\n')
    auth.chmod(0o600)
    output = tmp_path / "registry.json"
    previous = {
        "version": 1,
        "names": [active, cached],
        "schemas": {
            cached: {"schema_revision": 2, "manifest_version": 2, "fields": []},
        },
    }
    output.write_text(json.dumps(previous))
    return cache, sources, auth, output, previous


def _check_worker_report(
    capsys: pytest.CaptureFixture[str],
    events: list[tuple[tuple[str, str], dict[str, object]]],
) -> dict[str, object]:
    active = "com.samsung.health.active"
    report, update = [
        cast(dict[str, object], json.loads(line)) for line in capsys.readouterr().out.splitlines()
    ]
    counts = cast(dict[str, int], report["counts"])
    actionable = cast(dict[str, list[dict[str, object]]], report["actionable"])
    assert counts["higher"] == 1
    assert sum(counts.values()) == 1
    assert actionable["higher"][0]["name"] == active
    assert [kind for kind, _ in events] == [
        ("registry", "started"),
        ("catalog", "started"),
        ("catalog", "finished"),
        ("registry", "finished"),
    ]
    assert len({fields["run_id"] for _, fields in events}) == 1
    return update


@pytest.mark.parametrize("description_fails", [False, True])
def test_worker_shares_resolution_and_reports_before_updating(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    description_fails: bool,
):
    active, new, cached, parent = (
        "com.samsung.health.active",
        "com.samsung.health.new",
        "com.samsung.health.cached",
        "com.samsung.health.parent",
    )
    cache, sources, auth, output, previous = _prepare_worker_metadata(tmp_path)
    requests: list[tuple[str, list[str]]] = []
    events: list[tuple[tuple[str, str], dict[str, object]]] = []

    def samsung(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["Authorization"] == "synthetic"
        mode = request.url.params["meta_only"]
        names = cast(
            list[str], cast(dict[str, object], json.loads(request.content))["manifest_ids"]
        )
        requests.append((mode, names))
        if mode == "false":
            assert events[-1][0] == ("catalog", "finished")
            assert events[-1][1]["changed"] is True
            if description_fails:
                return httpx.Response(503)
        rows = [
            {
                "manifest_id": name,
                "manifest_cn": 2,
                "manifest_ver": 2,
                "push_id": "synthetic-route",
                "parent": parent if name == new else None,
                "data": (
                    f'<manifest xmlns="http://schemas.samsung.com/2014/10/iot" '
                    f'id="{name}" version="2"/>'
                ),
            }
            for name in names
        ]
        return httpx.Response(200, json={"list": rows})

    real_client = httpx.Client

    def client(*, trust_env: bool = True) -> httpx.Client:
        return real_client(trust_env=trust_env, transport=httpx.MockTransport(samsung))

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(
        metadata_worker.metric_registry.ops_journal,
        "emit",
        lambda component, event, **fields: events.append(((component, event), fields)),
    )
    result = metadata_worker._execute(cache, sources, auth, output)

    assert requests == [
        ("true", [active, cached, new]),
        ("true", [parent]),
        ("false", [active, new, parent]),
    ]
    update = _check_worker_report(capsys, events)
    if description_fails:
        assert result == "error"
        assert update == {"error": "registry refresh failed"}
        assert json.loads(output.read_text()) == previous
    else:
        assert result == "success"
        assert update["updated"] == 3
        registry = cast(dict[str, object], json.loads(output.read_text()))
        assert set(cast(dict[str, object], registry["schemas"])) == {active, cached, new, parent}


def test_worker_rejects_invalid_local_metadata(tmp_path: pathlib.Path):
    cache = tmp_path / "cache.sqlite3"
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute("CREATE TABLE unrelated (value)")
    assert (
        metadata_worker._execute(
            cache, tmp_path / "sources", tmp_path / "auth", tmp_path / "registry"
        )
        == "error"
    )


def test_worker_extracts_only_metadata_without_archive_scan(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    cache = tmp_path / "cache.sqlite3"
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute(
            "CREATE TABLE manifests (manifest_id, schema_revision, manifest_version, push_id)"
        )
        db.execute("INSERT INTO manifests VALUES ('com.samsung.health.sleep', 2, 1, 'private')")
        db.execute("CREATE TABLE documents (private_record)")
        db.execute("INSERT INTO documents VALUES ('private health data')")
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "names.txt").write_text("com.samsung.health.steps\n")
    captured: dict[str, object] = {}

    def update(
        names: str,
        _authorization: pathlib.Path,
        _output: pathlib.Path,
        *,
        catalog_data: str | None,
    ) -> int:
        assert catalog_data is not None
        captured["names"] = cast(list[str], json.loads(names))
        captured["catalog"] = cast(list[dict[str, object]], json.loads(catalog_data))
        return 0

    discover = metadata_worker.discover

    def local_discover(
        cache_path: pathlib.Path, archive_dir: pathlib.Path | None, source_dir: pathlib.Path
    ) -> list[str]:
        assert archive_dir is None
        return discover(cache_path, archive_dir, source_dir)

    monkeypatch.setattr(metadata_worker, "discover", local_discover)
    monkeypatch.setattr(metadata_worker.metric_registry, "update", update)
    assert (
        metadata_worker._execute(cache, sources, tmp_path / "auth", tmp_path / "output")
        == "success"
    )
    assert captured == {
        "names": ["com.samsung.health.sleep", "com.samsung.health.steps"],
        "catalog": [
            {"manifest_id": "com.samsung.health.sleep", "schema_revision": 2, "manifest_version": 1}
        ],
    }

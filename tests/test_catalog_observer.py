import io
import json
import pathlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass

import httpx
import pytest

from samsung_health_cloud import catalog_observer
from samsung_health_cloud.catalog_credentials import read_manifest_authorization

EXPECTED_AUTHORIZATION = "test-value"
PUSH = "synthetic-push"
NAMES = [f"com.samsung.health.item{i}" for i in range(6)]


@dataclass
class Observation:
    rows: list[dict[str, str | int]]
    response: list[dict[str, str | int]]
    status: int = 200


def run(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    observation: Observation,
) -> tuple[int, dict[str, object], list[tuple[str, str]]]:
    auth = tmp_path / "auth.env"
    auth.write_text(f"SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(EXPECTED_AUTHORIZATION)}\n")
    auth.chmod(0o600)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(observation.rows)))
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request):
        requests.append((request.method, str(request.url)))
        if request.method == "GET":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["authorization"] == EXPECTED_AUTHORIZATION
        return httpx.Response(observation.status, json={"list": observation.response})

    real_client = httpx.Client

    def client(*, trust_env: bool) -> httpx.Client:
        assert trust_env is False
        return real_client(transport=httpx.MockTransport(handler), trust_env=trust_env)

    monkeypatch.setattr(catalog_observer.httpx, "Client", client)
    result = catalog_observer.main(["--authorization-file", str(auth)])
    output = capsys.readouterr().out
    assert EXPECTED_AUTHORIZATION not in output and PUSH not in output
    assert all(
        "ers.samsungcloud.com/ers/" in url or "/shealth/v1/manifest/get?" in url
        for _, url in requests
    )
    return result, json.loads(output), requests


def test_all_observation_outcomes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    events: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(
        catalog_observer.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    rows = [{"manifest_id": n, "schema_revision": 2, "manifest_version": 1} for n in NAMES]

    def metadata(index: int, revision: int, version: int = 1) -> dict[str, str | int]:
        return {
            "manifest_id": NAMES[index],
            "manifest_cn": revision,
            "manifest_ver": version,
            "push_id": PUSH,
        }

    response = [
        metadata(0, 2),
        metadata(1, 3),
        metadata(2, 1),
        metadata(3, 2, 2),
        metadata(5, 2),
        metadata(5, 3),
    ]
    result, report, requests = run(tmp_path, monkeypatch, capsys, Observation(rows, response))
    assert result == 0
    counts = report["counts"]
    assert isinstance(counts, dict)
    assert counts == dict.fromkeys(catalog_observer._STATUSES, 1)
    raw_actionable = report["actionable"]
    assert isinstance(raw_actionable, dict)
    actionable_names: dict[str, list[object]] = {}
    for key, value in raw_actionable.items():
        assert isinstance(key, str) and isinstance(value, list)
        names = []
        for row in value:
            assert isinstance(row, dict)
            names.append(row["name"])
        actionable_names[key] = names
    assert actionable_names == dict(
        zip(catalog_observer._STATUSES[1:], ([name] for name in NAMES[1:]), strict=True)
    )
    higher, missing = raw_actionable["higher"], raw_actionable["missing"]
    assert isinstance(higher, list) and isinstance(higher[0], dict)
    assert isinstance(missing, list) and isinstance(missing[0], dict)
    assert higher[0]["observed_revision"] == 3
    assert missing[0]["observed_revision"] is None
    assert len(requests) == 2
    assert [event[0] for event in events] == [("catalog", "started"), ("catalog", "finished")]
    assert events[0][1]["run_id"] == events[1][1]["run_id"]
    assert events[1][1]["outcome"] == "ok"
    assert events[1][1]["schemas_checked"] == 6 and events[1][1]["changed"] is True
    assert isinstance(events[1][1]["duration_ms"], int)
    assert events[1][1]["duration_ms"] >= 0
    assert (
        EXPECTED_AUTHORIZATION not in str(events)
        and PUSH not in str(events)
        and NAMES[0] not in str(events)
    )


@pytest.mark.parametrize(
    "rows,status",
    [([], 200), ([{"manifest_id": NAMES[0], "schema_revision": 2, "manifest_version": 1}], 401)],
)
def test_empty_and_auth_failure_fail_visibly(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rows: list[dict[str, str | int]],
    status: int,
):
    events: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(
        catalog_observer.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    result, report, _ = run(tmp_path, monkeypatch, capsys, Observation(rows, [], status))
    assert result == 1 and report["error"]
    assert events[-1][1]["outcome"] == "error"


def test_interruption_is_recorded(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    events: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(
        catalog_observer.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    monkeypatch.setattr(
        catalog_observer, "parse_catalog", lambda _data: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    with pytest.raises(KeyboardInterrupt):
        catalog_observer.observe("[]", tmp_path / "auth")
    assert events[-1][1]["outcome"] == "cancelled"


def test_success_is_written_to_journal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    journal = tmp_path / "journal.db"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    rows = [{"manifest_id": NAMES[0], "schema_revision": 2, "manifest_version": 1}]
    response = [{"manifest_id": NAMES[0], "manifest_cn": 3, "manifest_ver": 1, "push_id": PUSH}]
    assert run(tmp_path, monkeypatch, capsys, Observation(rows, response))[0] == 0
    with closing(sqlite3.connect(journal)) as db, db:
        events: list[tuple[str, str, str]] = db.execute(
            "SELECT event, outcome, fields FROM events ORDER BY id"
        ).fetchall()
    assert [event[0] for event in events] == ["started", "finished"]
    assert events[1][1] == "ok"
    assert json.loads(events[1][2]) == {"schemas_checked": 1, "changed": True}


def test_authorization_requires_private_single_assignment(tmp_path: pathlib.Path):
    path = tmp_path / "auth"
    path.write_text(f"SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(EXPECTED_AUTHORIZATION)}\n")
    path.chmod(0o644)
    with pytest.raises(catalog_observer.SamsungHealthCloudError):
        read_manifest_authorization(path)
    path.chmod(0o600)
    path.write_text(
        f'SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(EXPECTED_AUTHORIZATION)}\nOTHER="x"\n'
    )
    with pytest.raises(catalog_observer.SamsungHealthCloudError):
        read_manifest_authorization(path)

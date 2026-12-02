import io
import json
import sqlite3
from contextlib import closing

import httpx
import pytest

from samsung_health_cloud import catalog_observer
from samsung_health_cloud.catalog_credentials import read_manifest_authorization

SECRET = "synthetic-secret"
PUSH = "synthetic-push"
NAMES = [f"com.samsung.health.item{i}" for i in range(6)]


def run(tmp_path, monkeypatch, capsys, rows, response, status=200):
    auth = tmp_path / "auth.env"
    auth.write_text(f"SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(SECRET)}\n")
    auth.chmod(0o600)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(rows)))
    requests = []

    def handler(request):
        requests.append((request.method, str(request.url)))
        if request.method == "GET":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["authorization"] == SECRET
        return httpx.Response(status, json={"list": response})

    real_client = httpx.Client

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(catalog_observer.httpx, "Client", client)
    result = catalog_observer.main(["--authorization-file", str(auth)])
    output = capsys.readouterr().out
    assert SECRET not in output and PUSH not in output
    assert all(
        "ers.samsungcloud.com/ers/" in url or "/shealth/v1/manifest/get?" in url
        for _, url in requests
    )
    return result, json.loads(output), requests


def test_all_observation_outcomes(tmp_path, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(
        catalog_observer.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    rows = [{"manifest_id": n, "schema_revision": 2, "manifest_version": 1} for n in NAMES]

    def metadata(index, revision, version=1):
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
    result, report, requests = run(tmp_path, monkeypatch, capsys, rows, response)
    assert result == 0
    assert report["counts"] == dict.fromkeys(catalog_observer._STATUSES, 1)
    assert {
        key: [row["name"] for row in value] for key, value in report["actionable"].items()
    } == dict(zip(catalog_observer._STATUSES[1:], ([name] for name in NAMES[1:]), strict=True))
    assert report["actionable"]["higher"][0]["observed_revision"] == 3
    assert report["actionable"]["missing"][0]["observed_revision"] is None
    assert len(requests) == 2
    assert [event[0] for event in events] == [("catalog", "started"), ("catalog", "finished")]
    assert events[0][1]["run_id"] == events[1][1]["run_id"]
    assert events[1][1]["outcome"] == "ok"
    assert events[1][1]["schemas_checked"] == 6 and events[1][1]["changed"] is True
    assert events[1][1]["duration_ms"] >= 0
    assert SECRET not in str(events) and PUSH not in str(events) and NAMES[0] not in str(events)


@pytest.mark.parametrize(
    "rows,status",
    [([], 200), ([{"manifest_id": NAMES[0], "schema_revision": 2, "manifest_version": 1}], 401)],
)
def test_empty_and_auth_failure_fail_visibly(tmp_path, monkeypatch, capsys, rows, status):
    events = []
    monkeypatch.setattr(
        catalog_observer.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    result, report, _ = run(tmp_path, monkeypatch, capsys, rows, [], status)
    assert result == 1 and report["error"]
    assert events[-1][1]["outcome"] == "error"


def test_interruption_is_recorded(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(
        catalog_observer.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    monkeypatch.setattr(
        catalog_observer, "parse_catalog", lambda _data: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    with pytest.raises(KeyboardInterrupt):
        catalog_observer.observe("[]", tmp_path / "auth")
    assert events[-1][1]["outcome"] == "cancelled"


def test_success_is_written_to_journal(tmp_path, monkeypatch, capsys):
    journal = tmp_path / "journal.db"
    monkeypatch.setenv("SAMSUNG_HEALTH_JOURNAL_PATH", str(journal))
    rows = [{"manifest_id": NAMES[0], "schema_revision": 2, "manifest_version": 1}]
    response = [{"manifest_id": NAMES[0], "manifest_cn": 3, "manifest_ver": 1, "push_id": PUSH}]
    assert run(tmp_path, monkeypatch, capsys, rows, response)[0] == 0
    with closing(sqlite3.connect(journal)) as db, db:
        events = db.execute("SELECT event, outcome, fields FROM events ORDER BY id").fetchall()
    assert [event[0] for event in events] == ["started", "finished"]
    assert events[1][1] == "ok"
    assert json.loads(events[1][2]) == {"schemas_checked": 1, "changed": True}


def test_authorization_requires_private_single_assignment(tmp_path):
    path = tmp_path / "auth"
    path.write_text(f"SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(SECRET)}\n")
    path.chmod(0o644)
    with pytest.raises(catalog_observer.SamsungHealthCloudError):
        read_manifest_authorization(path)
    path.chmod(0o600)
    path.write_text(f'SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(SECRET)}\nOTHER="x"\n')
    with pytest.raises(catalog_observer.SamsungHealthCloudError):
        read_manifest_authorization(path)

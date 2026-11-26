import io
import json

import httpx
import pytest

from samsung_health_cloud import catalog_observer

SECRET = "synthetic-secret"
PUSH = "synthetic-push"
NAMES = [f"com.samsung.health.item{i}" for i in range(6)]


def run(tmp_path, monkeypatch, capsys, rows, response, status=200):
    auth = tmp_path / "auth.env"
    auth.write_text(f'SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(SECRET)}\n')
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
    assert all("ers.samsungcloud.com/ers/" in url or "/shealth/v1/manifest/get?" in url for _, url in requests)
    return result, json.loads(output), requests


def test_all_observation_outcomes(tmp_path, monkeypatch, capsys):
    rows = [{"manifest_id": n, "schema_revision": 2, "manifest_version": 1} for n in NAMES]
    def metadata(index, revision, version=1):
        return {"manifest_id": NAMES[index], "manifest_cn": revision, "manifest_ver": version, "push_id": PUSH}
    response = [metadata(0, 2), metadata(1, 3), metadata(2, 1), metadata(3, 2, 2), metadata(5, 2), metadata(5, 3)]
    result, report, requests = run(tmp_path, monkeypatch, capsys, rows, response)
    assert result == 0
    assert report["counts"] == {s: 1 for s in catalog_observer._STATUSES}
    assert {key: [row["name"] for row in value] for key, value in report["actionable"].items()} == dict(
        zip(catalog_observer._STATUSES[1:], ([name] for name in NAMES[1:]), strict=True)
    )
    assert report["actionable"]["higher"][0]["observed_revision"] == 3
    assert report["actionable"]["missing"][0]["observed_revision"] is None
    assert len(requests) == 2


@pytest.mark.parametrize("rows,status", [([], 200), ([{"manifest_id": NAMES[0], "schema_revision": 2, "manifest_version": 1}], 401)])
def test_empty_and_auth_failure_fail_visibly(tmp_path, monkeypatch, capsys, rows, status):
    result, report, _ = run(tmp_path, monkeypatch, capsys, rows, [], status)
    assert result == 1 and report["error"]


def test_authorization_requires_private_single_assignment(tmp_path):
    path = tmp_path / "auth"
    path.write_text(f'SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(SECRET)}\n')
    path.chmod(0o644)
    with pytest.raises(catalog_observer.SamsungHealthCloudError):
        catalog_observer._authorization(path)
    path.chmod(0o600)
    path.write_text(f'SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION={json.dumps(SECRET)}\nOTHER="x"\n')
    with pytest.raises(catalog_observer.SamsungHealthCloudError):
        catalog_observer._authorization(path)

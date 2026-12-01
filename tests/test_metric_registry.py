import io
import json

import httpx
import pytest

from samsung_health_cloud import metric_registry
from samsung_health_cloud.manifest_resolver import ManifestResolver
from samsung_health_cloud.metric_registry import _parse, refresh

A = "com.samsung.health.active"
B = "com.samsung.health.inactive"
P = "com.samsung.health.parent"
HEADERS = {
    key: "test"
    for key in (
        "x-sc-device-model",
        "x-sc-os-type",
        "x-sc-os-version",
        "x-sc-network-mcc",
        "x-sc-network-mnc",
        "x-sc-device-csc",
        "x-sc-device-cc",
    )
}


def row(name, revision=1, **extra):
    return {
        "manifest_id": name,
        "manifest_cn": revision,
        "manifest_ver": 2,
        "push_id": "secret-route",
        **extra,
    }


def xml(name):
    return f'<manifest xmlns="http://schemas.samsung.com/2014/10/iot" id="{name}" version="2"><documentation><title>Test</title></documentation><property name="weight" type="float" unit="kg"><description>Weight in kg</description><validation min="0" max="300"/></property></manifest>'


def test_discovers_inactive_and_parent_and_skips_unchanged():
    requests = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        assert request.headers["Authorization"] == "secret"
        names = json.loads(request.content)["manifest_ids"]
        requests.append((request.url.params["meta_only"], names))
        if request.url.params["meta_only"] == "true":
            return httpx.Response(
                200, json={"list": [row(n, **({"parent": P} if n == A else {})) for n in names]}
            )
        return httpx.Response(200, json={"list": [row(n, data=xml(n)) for n in names]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        resolver = ManifestResolver(client, authorization="secret", device_headers=HEADERS)
        result = refresh(resolver, resolver.resolve({A, B}), {})
        assert set(result["schemas"]) == {A, B, P}
        field = result["schemas"][B]["fields"][0]
        assert field["path"] == ["weight"] and field["type"] == "float"
        assert field["attributes"]["unit"] == "kg"
        assert field["descriptions"][0]["text"] == "Weight in kg"
        assert field["constraints"][0] == {"min": "0", "max": "300"}
        assert field["formula"] is None
        assert result["summary"]["schemas"][B] == {"fields": 1, "described_fields": 1}
        assert result["schemas"][B]["titles"][0]["text"] == "Test"
        assert json.dumps(result["schemas"][B]).count("Weight in kg") == 1
        requests.clear()
        second = refresh(resolver, resolver.resolve(result["names"]), result)
        assert second["summary"]["unchanged"] == 3
        assert all(kind == "true" for kind, _ in requests)
        assert "secret-route" not in json.dumps(second)


def test_missing_conflicting_keep_old_and_bad_batch_does_not_mutate():
    old = {
        "version": 1,
        "names": [A, B],
        "schemas": {
            A: {"schema_revision": 0, "manifest_version": 1},
            B: {"schema_revision": 0, "manifest_version": 1},
        },
    }

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        return httpx.Response(200, json={"list": [row(A), row(A, 2)]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        resolver = ManifestResolver(client, authorization="secret", device_headers=HEADERS)
        result = refresh(resolver, resolver.resolve({A, B}), old)
    assert result["statuses"] == {A: "conflicting", B: "missing"}
    assert result["schemas"] == old["schemas"]

    def bad(request):
        if request.method == "GET":
            return httpx.Response(200, json={"default": "https://api.samsungcloud.com"})
        if request.url.params["meta_only"] == "true":
            return httpx.Response(200, json={"list": [row(A), row(B)]})
        return httpx.Response(200, json={"list": [row(A, data=xml(A)), row(B, data=xml(A))]})

    with httpx.Client(transport=httpx.MockTransport(bad)) as client, pytest.raises(ValueError):
        resolver = ManifestResolver(client, authorization="secret", device_headers=HEADERS)
        refresh(resolver, resolver.resolve({A, B}), old)
    assert old["schemas"][A]["schema_revision"] == 0


@pytest.mark.parametrize(
    "data", ["<!DOCTYPE manifest><manifest/>", '<!ENTITY x "x"><manifest/>', xml(B)]
)
def test_rejects_unsafe_or_wrong_xml(data):
    with pytest.raises(ValueError):
        _parse(data, A, 2)


@pytest.mark.parametrize("outcome", ["ok", "error", "cancelled"])
def test_main_journals_lifecycle(tmp_path, monkeypatch, capsys, outcome):
    events = []
    monkeypatch.setattr(
        metric_registry.ops_journal, "emit", lambda *args, **kwargs: events.append((args, kwargs))
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([A])))
    monkeypatch.setattr(metric_registry, "read_manifest_authorization", lambda path: "secret")
    monkeypatch.setattr(ManifestResolver, "resolve", lambda self, names: None)

    def run_refresh(*args):
        if outcome == "error":
            raise ValueError("secret")
        if outcome == "cancelled":
            raise KeyboardInterrupt
        return {
            "summary": {"updated": 1, "unchanged": 2, "missing": 1, "conflicting": 0, "schemas": {}}
        }

    monkeypatch.setattr(metric_registry, "refresh", run_refresh)
    args = ["--authorization-file", "auth", "--output", str(tmp_path / "registry.json")]
    if outcome == "cancelled":
        with pytest.raises(KeyboardInterrupt):
            metric_registry.main(args)
    else:
        assert metric_registry.main(args) == (0 if outcome == "ok" else 1)
        assert json.loads(capsys.readouterr().out)
    assert [event[0] for event in events] == [("registry", "started"), ("registry", "finished")]
    assert events[0][1]["run_id"] == events[1][1]["run_id"]
    assert events[1][1]["outcome"] == outcome and events[1][1]["duration_ms"] >= 0
    if outcome == "ok":
        assert events[1][1]["schemas_checked"] == 4 and events[1][1]["schemas_updated"] == 1
    assert A not in str(events) and "secret" not in str(events)

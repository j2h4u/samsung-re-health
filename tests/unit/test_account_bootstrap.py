from __future__ import annotations

import base64
import itertools
import json
import stat
import sys
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from samsung_health_cloud import cli
from samsung_health_cloud.account_auth import (
    AccountBootstrap,
    _trusted_auth_server_url,
    _validate_response_url,
)
from samsung_health_cloud.account_storage import write_json, write_text
from samsung_health_cloud.capture_redirect import is_expected_redirect_uri
from samsung_health_cloud.capture_redirect import main as capture_main
from samsung_health_cloud.constants import ENTRY_POINT_URL, REDIRECT_URI
from samsung_health_cloud.exceptions import AuthenticationError, SamsungHealthCloudError

FIXTURE = Path(__file__).parents[1] / "contract" / "fixtures" / "master-state-v1.synthetic.json"


def _public_key_b64() -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der = private_key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(der).decode()


def _redirect(state_key: str, *, auth_server: str = "https://synthetic.samsungosp.com") -> str:
    # Fixed synthetic AES-ECB/PKCS7 known-answer values preserve the legacy callback contract.
    server_values = {
        "https://synthetic.samsungosp.com": "f2aebbb5b5698836ca76dd5416c231c6fa6d2a010e8a8202dddd33f519908c6d1a190c99bd2d04ef85e4903e323f6319",
        "http://synthetic.samsungosp.com": "1ae98eef9d57d5325c347f5246831940b9196129456c251c00ccfc4f3d7a7388",
        "synthetic.samsungosp.com": "8f7626440161f8b87c15ca626b19c16890629d719c04c1ef129faecc98f8ad47",
    }
    response_key_values = {
        "pending-state-001": "499bf9b0d14170d8165f94d9098adc04adecda6e0cfbade50b7987f65477d085",
        "s": "3cc10c8e0bd78048c27b1aef8d7dad94fd5b8506bbc6b107b8819c7af4478d96",
    }
    values = {
        "state": response_key_values[state_key],
        "auth_server_url": server_values[auth_server],
        "code": "ca3726d6ded01d23ba2e26525745bef9",
        "retValue": "1619e719fbb4b80ac218bcf09a42954bc709f0af7c87d3aa251140742875b963",
    }
    return f"{REDIRECT_URI}?" + str(httpx.QueryParams(values))


def _entry_response(request: httpx.Request, *, url: str | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "chkDoNum": 1000,
            "pkiPublicKey": _public_key_b64(),
            "signInURI": "https://account.samsung.com/accounts/signInGate",
        },
        request=httpx.Request("GET", url or str(request.url)),
    )


def test_auth_start_uses_exact_entry_point_without_redirect_and_writes_account_pending(
    tmp_path: Path,
):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _entry_response(request)

    master = tmp_path / "samsung-account" / "master.json"
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    auth = AccountBootstrap(master_path=master, client=client)

    login_url = auth.start(country="FR", locale="fr-FR")

    assert [str(req.url) for req in requests] == [ENTRY_POINT_URL]
    query = parse_qs(urlsplit(login_url).query)
    assert query["locale"] == ["fr-FR"]
    assert query["mode"] == ["C"]
    assert query["svcParam"][0] != ""
    pending_path = master.parent / "pending.json"
    pending = cast(dict[str, object], json.loads(pending_path.read_text(encoding="utf-8")))
    assert set(pending) == {"code_verifier", "created_at", "device_id", "state"}
    assert len(cast(str, pending["code_verifier"])) == 43
    if sys.platform != "win32":
        assert stat.S_IMODE(pending_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(master.parent.stat().st_mode) == 0o700
    assert not (tmp_path / "samsung-find").exists()


def test_auth_start_rejects_hostile_final_entry_response_url():
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://evil.invalid/accounts/ANDROIDSDK/getEntryPoint"),
    )
    with pytest.raises(SamsungHealthCloudError, match=r"untrusted|URL|authority"):
        _validate_response_url(response, expected_url=ENTRY_POINT_URL, operation="entry point")


def test_auth_start_rejects_hostile_redirect_without_following_it(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302, headers={"location": "https://evil.invalid/steal"}, request=request
        )

    auth = AccountBootstrap(
        master_path=tmp_path / "samsung-account" / "master.json",
        client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
    )
    with pytest.raises(SamsungHealthCloudError, match="redirect"):
        auth.start()
    assert len(requests) == 1


def test_auth_complete_writes_only_private_neutral_master_with_fixture_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    master = tmp_path / "samsung-account" / "master.json"
    pending = master.parent / "pending.json"
    pending.parent.mkdir(mode=0o700)
    pending.write_text(
        json.dumps(
            {
                "state": "pending-state-001",
                "code_verifier": "v" * 43,
                "device_id": "synthetic-device",
                "created_at": 1000,
            }
        ),
        encoding="utf-8",
    )
    pending.chmod(0o600)
    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", lambda: 1001)
    callback = master.parent / "redirect.uri"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert not callback.exists()
        seen.append(request)
        return httpx.Response(
            200,
            json={"userauth_token": "synthetic-master-token", "userId": "synthetic-user-id"},
            request=request,
        )

    auth = AccountBootstrap(
        master_path=master, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    untrusted = _redirect("pending-state-001", auth_server="http://synthetic.samsungosp.com")
    write_text(callback, untrusted)
    with pytest.raises(AuthenticationError, match="untrusted authentication server"):
        auth.complete_from_file(callback)
    assert callback.read_text(encoding="utf-8") == untrusted
    assert pending.exists()
    assert not seen

    write_text(callback, _redirect("pending-state-001", auth_server="synthetic.samsungosp.com"))
    status = auth.complete_from_file(callback)

    assert status == {
        "authenticated": True,
        "device_id_present": True,
        "schema_version": 1,
        "user_id_present": True,
    }
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == "https://synthetic.samsungosp.com/auth/oauth2/authenticate"
    payload = cast(dict[str, object], json.loads(master.read_text(encoding="utf-8")))
    fixture = cast(dict[str, object], json.loads(FIXTURE.read_text(encoding="utf-8")))
    assert payload.keys() == fixture.keys()
    for section in ("account", "installation", "identity"):
        assert (
            cast(dict[str, object], payload[section]).keys()
            == cast(dict[str, object], fixture[section]).keys()
        )
    assert payload["schema"] == fixture["schema"]
    assert payload["schema_version"] == fixture["schema_version"]
    if sys.platform != "win32":
        assert stat.S_IMODE(master.stat().st_mode) == 0o600
    assert not pending.exists()
    assert not callback.exists()
    assert not (tmp_path / "samsung-find").exists()


def test_auth_complete_rejects_secret_post_redirect_and_does_not_write_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    master = tmp_path / "samsung-account" / "master.json"
    pending = master.parent / "pending.json"
    pending.parent.mkdir(mode=0o700)
    pending.write_text(
        json.dumps({"state": "s", "code_verifier": "v" * 43, "device_id": "d", "created_at": 1000}),
        encoding="utf-8",
    )
    pending.chmod(0o600)
    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", lambda: 1001)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"location": "https://evil.invalid/steal"}, request=request
        )

    auth = AccountBootstrap(
        master_path=master, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    callback = master.parent / "redirect.uri"
    write_text(callback, _redirect("s"))
    with pytest.raises(SamsungHealthCloudError, match="redirect"):
        auth.complete_from_file(callback)
    assert not master.exists()
    assert not callback.exists()


@pytest.mark.parametrize("authority", ["samsungosp.com.evil.invalid", "evil@samsungosp.com"])
def test_auth_complete_rejects_untrusted_or_ambiguous_bare_authority(authority: str):
    with pytest.raises(AuthenticationError, match="untrusted"):
        _trusted_auth_server_url(authority)


@pytest.mark.parametrize(
    "callback",
    [
        "ms-app://callback?state=x",
        f"{REDIRECT_URI}.evil?state=x",
        REDIRECT_URI.replace("ms-app://", "ms-app://evil@") + "?state=x",
        f"{REDIRECT_URI}/extra?state=x",
    ],
)
def test_callback_target_is_exact(callback: str):
    assert not is_expected_redirect_uri(callback)


def test_expired_pending_is_deleted_before_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    master = tmp_path / "samsung-account" / "master.json"
    pending = master.parent / "pending.json"
    pending.parent.mkdir(mode=0o700)
    pending.write_text(
        json.dumps({"state": "s", "code_verifier": "v" * 43, "device_id": "d", "created_at": 1000}),
        encoding="utf-8",
    )
    pending.chmod(0o600)
    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", lambda: 1901)

    auth = AccountBootstrap(
        master_path=master,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _request: pytest.fail("network called"))
        ),
    )
    callback = master.parent / "redirect.uri"
    write_text(callback, f"{REDIRECT_URI}?state=x")
    with pytest.raises(AuthenticationError, match="expired"):
        auth.complete_from_file(callback)
    assert not pending.exists()
    assert not callback.exists()


def test_generated_attempt_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Exercise generated replacement and exchange outcomes against a separate model."""
    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", lambda: 1001)
    monkeypatch.setattr(
        "samsung_health_cloud.account_auth.encrypt_svc_param", lambda *_args: "encrypted"
    )
    monkeypatch.setattr(
        "samsung_health_cloud.account_auth._decrypt_redirect",
        lambda *_args: ("https://synthetic.samsungosp.com", "code", "login"),
    )
    for index, (replace, success) in enumerate(itertools.product((False, True), repeat=2)):
        master = tmp_path / str(index) / "master.json"
        pending = master.with_name("pending.json")
        attempt = {"state": "a", "code_verifier": "v", "device_id": "d", "created_at": 1000}
        newer = {**attempt, "state": "b"}
        write_json(pending, attempt)

        def handler(
            request: httpx.Request,
            replace: bool = replace,
            pending: Path = pending,
            newer: dict[str, object] = newer,
            success: bool = success,
        ) -> httpx.Response:
            if replace:
                write_json(pending, newer)
            return httpx.Response(
                200 if success else 500,
                json={"userauth_token": "synthetic-token", "userId": "synthetic-user"},
                request=request,
            )

        auth = AccountBootstrap(
            master_path=master, client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        if success and not replace:
            auth.complete(f"{REDIRECT_URI}?state=x")
        else:
            with pytest.raises(SamsungHealthCloudError) as error:
                auth.complete(f"{REDIRECT_URI}?state=x")
            assert "synthetic-token" not in str(error.value)
        # Contract oracle: only a successful, still-current attempt can publish.
        assert master.exists() == (success and not replace)
        assert (json.loads(pending.read_text()) if pending.exists() else None) == (
            newer if replace else None if success else attempt
        )


def test_failed_start_keeps_existing_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pending = tmp_path / "pending.json"
    old = {"state": "old", "code_verifier": "v", "device_id": "d", "created_at": 1000}
    write_json(pending, old)
    monkeypatch.setattr(
        "samsung_health_cloud.account_auth.encrypt_svc_param", lambda *_args: "encrypted"
    )
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"chkDoNum": 1, "pkiPublicKey": "key", "signInURI": "https://evil.invalid/"},
                request=request,
            )
        )
    )
    with pytest.raises(SamsungHealthCloudError):
        AccountBootstrap(master_path=tmp_path / "master.json", client=client).start()
    assert json.loads(pending.read_text()) == old


def test_generated_login_sequences(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", lambda: 1001)
    monkeypatch.setattr("samsung_health_cloud.account_auth.encrypt_svc_param", lambda *_args: "x")
    monkeypatch.setattr(
        "samsung_health_cloud.account_auth._decrypt_redirect",
        lambda *_args: ("https://synthetic.samsungosp.com", "code", "login"),
    )

    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "chkDoNum": 1,
                    "pkiPublicKey": "key",
                    "signInURI": "https://account.samsung.com/accounts/signin",
                },
                request=request,
            )
        return httpx.Response(
            200, json={"userauth_token": "token", "userId": "user"}, request=request
        )

    for i, events in enumerate(itertools.product(("start", "finish", "invalid"), repeat=3)):
        master = tmp_path / str(i) / "master.json"
        pending = master.with_name("pending.json")
        auth = AccountBootstrap(
            master_path=master, client=httpx.Client(transport=httpx.MockTransport(handler))
        )
        active = False
        published = False
        for event in events:
            if event == "start":
                auth.start()
                active = True
            elif event == "invalid" and active:
                with pytest.raises(AuthenticationError):
                    auth.complete("ms-app://wrong")
            elif event == "finish" and active:
                auth.complete(f"{REDIRECT_URI}?state=x")
                active, published = False, True
            else:
                with pytest.raises(SamsungHealthCloudError):
                    auth.complete(f"{REDIRECT_URI}?state=x")
            assert pending.exists() == active
            assert master.exists() == published


def test_expiry_does_not_remove_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pending = tmp_path / "pending.json"
    old = {"state": "old", "code_verifier": "v", "device_id": "d", "created_at": 1000}
    newer = {**old, "state": "new"}
    write_json(pending, old)

    def clock():
        write_json(pending, newer)
        return 1901

    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", clock)
    with pytest.raises(AuthenticationError, match="expired"):
        AccountBootstrap(master_path=tmp_path / "master.json", client=httpx.Client()).complete(
            f"{REDIRECT_URI}?state=x"
        )
    assert json.loads(pending.read_text()) == newer


def test_capture_redirect_writes_private_account_file_and_rejects_wrong_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = tmp_path / "samsung-account" / "redirect.uri"
    monkeypatch.setenv("SAMSUNG_ACCOUNT_REDIRECT_PATH", str(target))
    good = f"{REDIRECT_URI}?state=synthetic"

    assert capture_main(["capture_redirect", good]) == 0
    assert target.read_text(encoding="utf-8") == good
    if sys.platform != "win32":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    target.unlink()
    assert capture_main(["capture_redirect", "ms-app://wrong?state=synthetic"]) == 2
    assert not target.exists()


def test_account_status_is_non_secret(tmp_path: Path):
    master = tmp_path / "samsung-account" / "master.json"
    master.parent.mkdir(mode=0o700)
    fixture = cast(dict[str, object], json.loads(FIXTURE.read_text(encoding="utf-8")))
    master.write_text(json.dumps(fixture), encoding="utf-8")
    master.chmod(0o600)

    status = AccountBootstrap(master_path=master, client=httpx.Client()).public_status()

    rendered = json.dumps(status)
    assert status["authenticated"] is True
    assert "synthetic-test-master-token-not-real" not in rendered
    assert "synthetic-test-user@example.invalid" not in rendered
    assert "synthetic-test-user-id" not in rendered


def test_health_cli_exposes_independent_account_bootstrap_commands():
    parser = cli.build_parser()
    for argv, command in (
        (["install-handler"], "install-handler"),
        (["auth-start", "--country", "fr", "--locale", "fr-FR"], "auth-start"),
        (["auth-complete"], "auth-complete"),
        (["account-status"], "account-status"),
    ):
        assert parser.parse_args(argv, namespace=cli.CliArgs()).command == command


def test_cli_account_status_emits_non_secret_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    master = tmp_path / "samsung-account" / "master.json"
    master.parent.mkdir(mode=0o700)
    master.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    master.chmod(0o600)

    assert cli.main(["--master-state", str(master), "account-status"]) == 0
    output = capsys.readouterr().out
    payload = cast(dict[str, object], json.loads(output))
    assert cast(dict[str, object], payload["data"])["authenticated"] is True
    assert "synthetic-test-master-token-not-real" not in output
    assert "synthetic-test-user@example.invalid" not in output


def test_cli_auth_complete_keeps_redirect_when_local_validation_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    master = tmp_path / "samsung-account" / "master.json"
    redirect = master.parent / "redirect.uri"
    write_json(
        master.with_name("pending.json"),
        {"state": "s", "code_verifier": "v" * 43, "device_id": "d", "created_at": 1000},
    )
    write_text(redirect, "ms-app://wrong?state=synthetic")
    monkeypatch.setattr("samsung_health_cloud.account_auth.time.time", lambda: 1001)

    assert cli.main(["--master-state", str(master), "auth-complete"]) == 3
    capsys.readouterr()
    assert redirect.exists()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="xdg-mime handler installation is Linux-only"
)
def test_install_handler_targets_health_capture_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "samsung_health_cloud.account_operations.shutil.which",
        lambda _name: "/usr/bin/xdg-mime",
    )
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> None:
        calls.append(command)

    monkeypatch.setattr("samsung_health_cloud.account_operations.subprocess.run", fake_run)
    master = tmp_path / ".config" / "samsung-account" / "master.json"

    result = cli.install_account_handler(master)

    desktop = Path(str(result["handler"]))
    content = desktop.read_text(encoding="utf-8")
    assert "-m samsung_health_cloud.capture_redirect %u" in content
    assert "SAMSUNG_ACCOUNT_REDIRECT_PATH=" in content
    assert "samsung_find" not in content
    assert calls == [
        [
            "/usr/bin/xdg-mime",
            "default",
            desktop.name,
            "x-scheme-handler/ms-app",
        ]
    ]


def test_cli_account_commands_delegate_to_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls = []
    monkeypatch.setattr(cli, "account_status", lambda path: calls.append(("status", path)) or {})
    monkeypatch.setattr(
        cli,
        "start_login",
        lambda path, country, locale: calls.append(("start", path, country, locale)) or "url",
    )
    monkeypatch.setattr(cli, "complete_login", lambda path: calls.append(("complete", path)) or {})
    master = tmp_path / "master.json"
    parser = cli.build_parser()
    for command in (["account-status"], ["auth-start", "--country", "fr"], ["auth-complete"]):
        _result, code = cli._account_command(
            parser.parse_args(["--master-state", str(master), *command], namespace=cli.CliArgs())
        )
        assert code == 0
    assert calls == [("status", master), ("start", master, "fr", "en-US"), ("complete", master)]

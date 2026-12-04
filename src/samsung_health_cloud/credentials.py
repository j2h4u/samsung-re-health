from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

from .auth import AuthenticationError, SamsungHealthCloudError
from .file_lock import secure_read_file

__all__ = [
    "ALLOWED_AUTH_HOST_SUFFIXES",
    "MasterCredentials",
    "default_master_state_path",
    "legacy_find_state_path",
    "load_master_credentials",
    "resolve_master_state_path",
    "validate_master_state_v1",
]

_HTTPS_PORT = 443
ALLOWED_AUTH_HOST_SUFFIXES = ("samsungosp.com", "samsungcloud.com", "samsung.com")
_V1_AUTH_SERVER_PATTERN = re.compile(
    r"^https://(?:(?:[A-Za-z0-9-]+\.)*samsungosp\.com|account\.samsung\.com)/?$"
)


@dataclass(frozen=True, slots=True, repr=False)
class MasterCredentials:
    token: str
    login_id: str
    physical_address: str
    auth_server_url: str
    user_id: str = ""
    generation: str = ""

    def __repr__(self) -> str:
        return "MasterCredentials(token='<redacted>', login_id='<redacted>')"


def _trusted_legacy_host(hostname: str) -> bool:
    return any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in ALLOWED_AUTH_HOST_SUFFIXES
    )


def _validate_legacy_auth_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise SamsungHealthCloudError("invalid Samsung auth server authority: must be HTTPS")
    if not parsed.hostname:
        raise SamsungHealthCloudError("invalid Samsung auth server authority: missing hostname")
    if parsed.username or parsed.password:
        raise SamsungHealthCloudError("invalid Samsung auth server authority: userinfo forbidden")
    if parsed.port not in (None, _HTTPS_PORT):
        raise SamsungHealthCloudError(
            "invalid Samsung auth server authority: non-443 port forbidden"
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise SamsungHealthCloudError("invalid Samsung auth server authority: root URL required")
    hostname = parsed.hostname.lower()
    if not _trusted_legacy_host(hostname):
        raise SamsungHealthCloudError(
            f"invalid Samsung auth server authority: untrusted host domain '{hostname}'"
        )
    return f"https://{hostname}"


def _validate_v1_timestamp(field: str, timestamp: object) -> None:
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or timestamp < 0:
        raise SamsungHealthCloudError(f"invalid master state {field}")


def _validate_v1_header(payload: dict[str, object]) -> None:
    expected_top_keys = {
        "schema",
        "schema_version",
        "generation",
        "created_at",
        "updated_at",
        "account",
        "installation",
        "identity",
    }
    if set(payload.keys()) != expected_top_keys:
        raise SamsungHealthCloudError(
            "Samsung master state v1 has invalid keys (missing or unknown keys)"
        )

    if payload["schema"] != "io.github.charlesbel.samsung-account.master":
        raise SamsungHealthCloudError(
            f"invalid master state schema identifier: {payload['schema']}"
        )
    if isinstance(payload["schema_version"], bool) or payload["schema_version"] != 1:
        raise SamsungHealthCloudError(
            f"unsupported master state schema version: {payload['schema_version']}"
        )
    if not isinstance(payload["generation"], str) or not payload["generation"]:
        raise SamsungHealthCloudError("invalid master state generation")
    for field in ("created_at", "updated_at"):
        _validate_v1_timestamp(field, payload[field])


def _required_v1_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise SamsungHealthCloudError(f"invalid master state {field}")
    return value


def _validate_v1_account(account: object) -> tuple[str, str]:
    if not isinstance(account, dict):
        raise SamsungHealthCloudError("invalid master state account object")
    account = cast("dict[str, object]", account)
    if set(account.keys()) - {"login_id", "user_id"} != set() or "login_id" not in account:
        raise SamsungHealthCloudError(
            "invalid master state account keys (missing login_id or unknown keys)"
        )
    login_id = _required_v1_text(account["login_id"], "login_id")
    user_id = account.get("user_id")
    if user_id is not None and not isinstance(user_id, str):
        raise SamsungHealthCloudError("invalid master state user_id")

    return login_id, user_id or ""


def _validate_v1_installation(installation: object) -> str:
    if not isinstance(installation, dict):
        raise SamsungHealthCloudError("invalid master state installation keys")
    installation = cast("dict[str, object]", installation)
    if set(installation) != {"physical_address"}:
        raise SamsungHealthCloudError("invalid master state installation keys")
    return _required_v1_text(installation["physical_address"], "physical_address")


def _validate_v1_identity(identity: object) -> tuple[str, str]:
    if not isinstance(identity, dict):
        raise SamsungHealthCloudError("invalid master state identity keys")
    identity = cast("dict[str, object]", identity)
    if set(identity) != {
        "auth_server_url",
        "userauth_token",
    }:
        raise SamsungHealthCloudError("invalid master state identity keys")
    userauth_token = _required_v1_text(identity["userauth_token"], "userauth_token")
    auth_server_url = _required_v1_text(identity["auth_server_url"], "auth_server_url")

    # Strict URL validation matching schema
    if not _V1_AUTH_SERVER_PATTERN.fullmatch(auth_server_url):
        raise SamsungHealthCloudError(
            f"invalid Samsung auth server authority domain: {auth_server_url}"
        )

    return userauth_token, auth_server_url


def validate_master_state_v1(payload: dict[str, object]) -> MasterCredentials:
    _validate_v1_header(payload)
    login_id, user_id = _validate_v1_account(payload["account"])
    physical_address = _validate_v1_installation(payload["installation"])
    userauth_token, auth_server_url = _validate_v1_identity(payload["identity"])
    return MasterCredentials(
        token=userauth_token,
        login_id=login_id,
        physical_address=physical_address,
        auth_server_url=auth_server_url,
        user_id=user_id,
        generation=cast("str", payload["generation"]),
    )


def load_master_credentials(path: Path) -> MasterCredentials:
    """Read and validate Samsung master credentials from disk with fail-closed security checks."""
    lock_path = path.with_name(f"{path.name}.lock")
    try:
        content = secure_read_file(path, sidecar_lock_path=lock_path, require_private=True)
    except FileNotFoundError as exc:
        raise AuthenticationError("Samsung master account is missing") from exc
    try:
        payload = cast("object", json.loads(content))
    except ValueError as exc:
        raise SamsungHealthCloudError("unable to parse Samsung master state as JSON") from exc

    if not isinstance(payload, dict):
        raise SamsungHealthCloudError("invalid Samsung master state payload structure")
    payload = cast("dict[str, object]", payload)

    # Check if payload is schema-versioned v1
    if (
        payload.get("schema") == "io.github.charlesbel.samsung-account.master"
        or "schema_version" in payload
    ):
        return validate_master_state_v1(payload)

    return _load_legacy_credentials(payload)


def _legacy_identity(payload: dict[str, object]) -> tuple[object, object]:
    tokens_value = payload.get("tokens")
    account_value = payload.get("account")
    tokens = cast("dict[str, object]", tokens_value) if isinstance(tokens_value, dict) else {}
    account = cast("dict[str, object]", account_value) if isinstance(account_value, dict) else {}
    token = (
        payload.get("userauth_token")
        or tokens.get("persistent_master_token")
        or payload.get("persistent_master_token")
    )
    login_id = (
        payload.get("login_id")
        or payload.get("account_email")
        or payload.get("email")
        or account.get("email")
    )
    return token, login_id


def _load_legacy_credentials(payload: dict[str, object]) -> MasterCredentials:
    token, login_id = _legacy_identity(payload)
    physical_address = payload.get("device_id")
    auth_server_url = payload.get("auth_server_url")
    user_id = payload.get("user_id") or ""
    required = (token, login_id, physical_address, auth_server_url)

    if not all(isinstance(val, str) and val for val in required):
        raise SamsungHealthCloudError(
            "Samsung master state is missing required authentication fields"
        )

    token, login_id, physical_address, auth_server_url = cast("tuple[str, str, str, str]", required)
    _validate_legacy_auth_url(auth_server_url)

    return MasterCredentials(
        token=token,
        login_id=login_id,
        physical_address=physical_address,
        auth_server_url=auth_server_url,
        user_id=user_id if isinstance(user_id, str) else "",
        generation="",
    )


def _shared_config_dir(app_name: str) -> Path:
    """Resolve shared Samsung state exactly like samsung-re-find on each OS."""
    if sys.platform == "win32":
        roaming = os.environ.get("APPDATA")
        base = Path(roaming) if roaming else Path.home() / "AppData" / "Roaming"
        return base / app_name
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app_name
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    return base / app_name


def default_master_state_path() -> Path:
    return _shared_config_dir("samsung-account") / "master.json"


def legacy_find_state_path() -> Path:
    return _shared_config_dir("samsung-find") / "state.json"


def resolve_master_state_path(
    injected: Path | str | None = None,
    cli_override: Path | str | None = None,
) -> Path:
    if injected is not None:
        return Path(injected)
    if cli_override is not None:
        return Path(cli_override)
    env_path = os.environ.get("SAMSUNG_ACCOUNT_MASTER_STATE")
    if env_path:
        return Path(env_path)

    default_path = default_master_state_path()
    if not default_path.exists():
        legacy = legacy_find_state_path()
        if legacy.exists():
            sys.stderr.write(
                f"Warning: using legacy Samsung Find state at {legacy}. "
                f"Migrate to neutral master state v1 ({default_path}).\n"
            )
            return legacy

    return default_path

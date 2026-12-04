from __future__ import annotations

import os
import shlex
import shutil
import subprocess  # nosec B404
import sys
import time
from pathlib import Path

import httpx

from .account_auth import AccountBootstrap
from .account_paths import resolve_redirect_path
from .cache import HealthCache
from .config import HealthConfig
from .credentials import (
    default_master_state_path,
    load_master_credentials,
    resolve_master_state_path,
)
from .exceptions import SamsungHealthError, StateError, UsageError
from .state import StateStore

_DEFAULT_MASTER_STATE = default_master_state_path()


def health_status(store: StateStore) -> dict[str, object]:
    state = store.load()
    return {
        "health_access_token_present": bool(state.health_access_token),
        "health_access_expires_at": state.health_access_expires_at,
        "health_refresh_token_present": bool(state.health_refresh_token),
        "health_refresh_expires_at": state.health_refresh_expires_at,
        "cloud_token_present": bool(state.cloud_token),
        "cloud_expires_at": state.cloud_expires_at,
        "registration_present": bool(state.registration_id),
        "user_id_present": bool(state.user_id),
        "cdid_present": bool(state.cdid),
    }


def master_state_for_consumption(path: Path) -> Path:
    """Keep legacy reads without redirecting bootstrap writes away from samsung-account."""
    if (
        path == _DEFAULT_MASTER_STATE
        and not path.exists()
        and "SAMSUNG_ACCOUNT_MASTER_STATE" not in os.environ
    ):
        return resolve_master_state_path()
    return path


def cli_doctor(master_path: Path, state_path: Path, cache_path: Path) -> dict[str, object]:
    master_state = master_state_for_consumption(master_path)
    cache = HealthCache(cache_path) if cache_path.exists() else None
    catalog = cache.load() if cache and cache.catalog_exists() else []
    usage = shutil.disk_usage(state_path.parent if state_path.parent.exists() else Path.home())
    return {
        "ok": all(
            (
                master_state.exists(),
                state_path.exists(),
                bool(catalog),
                cache_path.exists(),
            )
        ),
        "master_state_present": master_state.exists(),
        "health_state_present": state_path.exists(),
        "health_state_mode": oct(state_path.stat().st_mode & 0o777)
        if state_path.exists()
        else None,
        "catalog_present": bool(catalog),
        "catalog_count": len(catalog),
        "cache_present": cache_path.exists(),
        "free_bytes": usage.free,
    }


def install_account_handler(master_path: str | Path | None = None) -> dict[str, object]:
    if not sys.platform.startswith("linux"):
        raise UsageError("install-handler is currently supported on Linux only")
    redirect_path = resolve_redirect_path(master_path)
    applications = Path("~/.local/share/applications").expanduser()
    applications.mkdir(parents=True, exist_ok=True)
    desktop = applications / "samsung-health-account-callback.desktop"
    exec_line = (
        f"env SAMSUNG_ACCOUNT_REDIRECT_PATH={shlex.quote(str(redirect_path))} "
        f"{shlex.quote(sys.executable)} -m samsung_health_cloud.capture_redirect %u"
    )
    desktop.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Samsung Account private callback\n"
        f"Exec={exec_line}\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "MimeType=x-scheme-handler/ms-app;\n",
        encoding="utf-8",
    )
    desktop.chmod(0o700)
    xdg_mime = shutil.which("xdg-mime")
    if not xdg_mime:
        raise StateError("xdg-mime is required to install the callback handler")
    subprocess.run(  # noqa: S603 - Resolved xdg-mime with the fixed callback association.
        [xdg_mime, "default", desktop.name, "x-scheme-handler/ms-app"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {
        "installed": True,
        "handler": str(desktop),
        "redirect_file": str(redirect_path),
    }


def account_status(master_path: str | Path | None) -> dict[str, bool | int]:
    with AccountBootstrap(master_path=master_path) as account:
        return account.public_status()


def start_login(master_path: str | Path | None, country: str, locale: str) -> str:
    with httpx.Client(timeout=30.0, follow_redirects=False) as client:
        return AccountBootstrap(master_path=master_path, client=client).start(country, locale)


def complete_login(master_path: str | Path | None) -> dict[str, bool | int]:
    with httpx.Client(timeout=30.0, follow_redirects=False) as client:
        account = AccountBootstrap(master_path=master_path, client=client)
        return account.complete_from_file(resolve_redirect_path(master_path))


def sdk_doctor(config: HealthConfig, cache: HealthCache) -> dict[str, object]:
    manifests = cache.load() if cache.catalog_exists() else []
    state_dir = config.state_path.parent
    usage_dir = state_dir if state_dir.exists() else Path.home()
    usage = shutil.disk_usage(usage_dir)

    master_exists = config.master_state_path.exists()
    master_valid = False
    if master_exists:
        try:
            load_master_credentials(config.master_state_path)
            master_valid = True
        except (SamsungHealthError, OSError, UnicodeError, ValueError):
            master_valid = False

    state_exists = config.state_path.exists()
    cache_exists = config.cache_path.exists()
    catalog_exists = cache.catalog_exists()

    return {
        "ok": bool(cache_exists or catalog_exists),
        "master_state_path": str(config.master_state_path),
        "master_state_present": master_exists,
        "master_state_valid": master_valid,
        "health_state_path": str(config.state_path),
        "health_state_present": state_exists,
        "catalog_path": str(config.cache_path),
        "catalog_present": catalog_exists,
        "catalog_count": len(manifests),
        "cache_db": str(config.cache_path),
        "cache_present": cache_exists,
        "free_bytes": usage.free,
        "timezone": str(config.timezone),
    }


def sdk_status(store: StateStore) -> dict[str, object]:
    state = store.load()
    now = int(time.time())
    return {
        "health_access_token_present": bool(state.health_access_token),
        "health_access_expires_at": state.health_access_expires_at,
        "health_access_expired": bool(
            state.health_access_expires_at and state.health_access_expires_at <= now
        ),
        "health_refresh_token_present": bool(state.health_refresh_token),
        "health_refresh_expires_at": state.health_refresh_expires_at,
        "health_refresh_expired": bool(
            state.health_refresh_expires_at and state.health_refresh_expires_at <= now
        ),
        "cloud_token_present": bool(state.cloud_token),
        "cloud_expires_at": state.cloud_expires_at,
        "cloud_token_expired": bool(state.cloud_expires_at and state.cloud_expires_at <= now),
        "user_id_present": bool(state.user_id),
        "cdid_present": bool(state.cdid),
        "registration_id_present": bool(state.registration_id),
    }

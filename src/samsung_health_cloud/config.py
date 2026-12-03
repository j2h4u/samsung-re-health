from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import platformdirs

from .credentials import resolve_master_state_path
from .exceptions import UsageError
from .models import DeviceProfile

APP_NAME = "samsung-health-cloud"


def _default_state_path() -> Path:
    return Path(platformdirs.user_state_dir(APP_NAME)) / "state.json"


def _default_cache_path() -> Path:
    return Path(platformdirs.user_data_dir(APP_NAME)) / "health.sqlite3"


def _cache_path(value: Path | str | None) -> Path:
    if value is not None:
        return Path(value)
    if "SAMSUNG_HEALTH_CACHE" in os.environ:
        return Path(os.environ["SAMSUNG_HEALTH_CACHE"])
    if "SAMSUNG_HEALTH_CACHE_DB" in os.environ:
        return Path(os.environ["SAMSUNG_HEALTH_CACHE_DB"])
    return _default_cache_path()


def _parse_timezone(tz: str | ZoneInfo) -> ZoneInfo:
    if isinstance(tz, ZoneInfo):
        return tz
    try:
        return ZoneInfo(tz)
    except ZoneInfoNotFoundError as exc:
        raise UsageError(f"invalid timezone name: '{tz}'") from exc


def _profile_from_env() -> DeviceProfile:
    names = {
        "SAMSUNG_HEALTH_DEVICE_MODEL": "model_name",
        "SAMSUNG_HEALTH_DEVICE_ALIAS": "alias",
        "SAMSUNG_HEALTH_COUNTRY_CODE": "country_code",
        "SAMSUNG_HEALTH_ANDROID_SDK": "android_sdk",
        "SAMSUNG_HEALTH_ANDROID_RELEASE": "android_release",
        "SAMSUNG_HEALTH_PLATFORM_VERSION": "platform_version",
        "SAMSUNG_HEALTH_DEVICE_TYPE": "device_type",
    }
    return DeviceProfile(
        **{field: os.environ[name] for name, field in names.items() if name in os.environ}
    )


def _timeout(value: float | str) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise UsageError("timeout must be a positive finite number at most 300 seconds") from exc
    max_timeout = 300.0
    if isinstance(value, bool) or not 0 < numeric <= max_timeout:
        raise UsageError("timeout must be a positive finite number at most 300 seconds")
    return numeric


@dataclass(frozen=True, slots=True)
class HealthConfig:
    master_state_path: Path = field(default_factory=resolve_master_state_path)
    state_path: Path = field(default_factory=_default_state_path)
    cache_path: Path = field(default_factory=_default_cache_path)
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    device_profile: DeviceProfile = field(default_factory=DeviceProfile)
    timeout: float = 30.0

    # Preserve the public positional constructor signature.
    def __init__(  # noqa: PLR0913, PLR0917
        self,
        master_state_path: Path | str | None = None,
        state_path: Path | str | None = None,
        cache_path: Path | str | None = None,
        timezone: str | ZoneInfo | None = None,
        device_profile: DeviceProfile | None = None,
        timeout: float | None = None,
    ) -> None:
        # Precedence: argument > environment > default

        # master_state_path
        if master_state_path is not None:
            resolved_master = Path(master_state_path)
        elif "SAMSUNG_ACCOUNT_MASTER_STATE" in os.environ:
            resolved_master = Path(os.environ["SAMSUNG_ACCOUNT_MASTER_STATE"])
        else:
            resolved_master = resolve_master_state_path()

        # state_path
        if state_path is not None:
            resolved_state = Path(state_path)
        elif "SAMSUNG_HEALTH_STATE" in os.environ:
            resolved_state = Path(os.environ["SAMSUNG_HEALTH_STATE"])
        else:
            resolved_state = _default_state_path()

        resolved_cache = _cache_path(cache_path)

        resolved_tz = _parse_timezone(
            timezone if timezone is not None else os.environ.get("SAMSUNG_HEALTH_TIMEZONE", "UTC")
        )

        resolved_profile = device_profile if device_profile is not None else _profile_from_env()
        resolved_timeout = (
            timeout if timeout is not None else os.environ.get("SAMSUNG_HEALTH_TIMEOUT", "30.0")
        )
        numeric_timeout = _timeout(resolved_timeout)

        object.__setattr__(self, "master_state_path", resolved_master)
        object.__setattr__(self, "state_path", resolved_state)
        object.__setattr__(self, "cache_path", resolved_cache)
        object.__setattr__(self, "timezone", resolved_tz)
        object.__setattr__(self, "device_profile", resolved_profile)
        object.__setattr__(self, "timeout", numeric_timeout)

    @classmethod
    def from_env(cls) -> HealthConfig:
        master_env = os.environ.get("SAMSUNG_ACCOUNT_MASTER_STATE")
        state_env = os.environ.get("SAMSUNG_HEALTH_STATE")
        cache_env = os.environ.get("SAMSUNG_HEALTH_CACHE") or os.environ.get(
            "SAMSUNG_HEALTH_CACHE_DB"
        )
        tz_env = os.environ.get("SAMSUNG_HEALTH_TIMEZONE", "UTC")
        timeout_env = float(os.environ.get("SAMSUNG_HEALTH_TIMEOUT", "30.0"))

        try:
            profile = _profile_from_env()
        except ValueError as exc:
            raise UsageError(f"invalid device profile environment configuration: {exc}") from exc

        return cls(
            master_state_path=master_env,
            state_path=state_env,
            cache_path=cache_env,
            timezone=tz_env,
            device_profile=profile,
            timeout=timeout_env,
        )

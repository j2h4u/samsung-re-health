from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess  # nosec B404
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import asdict
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import ops_journal
from .account_auth import AccountBootstrap
from .account_paths import resolve_redirect_path
from .analysis_engine import MAX_MS, HealthAnalysisEngine, period_bounds
from .analytics import HEART_RATE, SLEEP, STEP_DAILY, WEIGHT, HealthAnalytics
from .auth import HealthAuth, SamsungHealthCloudError
from .cache import HealthCache
from .catalog import ManifestInfo
from .cli_parser import DEFAULT_EXPORT_ROOT, DEFAULT_MASTER_STATE, build_parser
from .credentials import resolve_master_state_path
from .data import CloudDataClient
from .exceptions import (
    AuthenticationError,
    NetworkError,
    StateError,
    UsageError,
)
from .exporter import JsonlExporter
from .filters import filter_records, parse_instant_ms, parse_until_ms
from .models import DeviceProfile
from .scsp import ScspIdentity
from .semantics import field_semantics
from .serialization import envelope, error_envelope, format_output
from .service import SamsungHealthService
from .state import StateStore
from .sync import CacheSynchronizer
from .universal import resolve_manifest

CORE_MANIFEST_IDS = (STEP_DAILY, SLEEP, HEART_RATE, WEIGHT)


def _status(store: StateStore) -> dict[str, object]:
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


def _master_state_for_consumption(path: Path) -> Path:
    """Keep legacy reads without redirecting bootstrap writes away from samsung-account."""
    if (
        path == DEFAULT_MASTER_STATE
        and not path.exists()
        and "SAMSUNG_ACCOUNT_MASTER_STATE" not in os.environ
    ):
        return resolve_master_state_path()
    return path


def _doctor(args: argparse.Namespace) -> dict[str, object]:
    master_state = _master_state_for_consumption(args.master_state)
    cache = HealthCache(args.cache) if args.cache.exists() else None
    catalog = cache.load() if cache and cache.catalog_exists() else []
    usage = shutil.disk_usage(args.state.parent if args.state.parent.exists() else Path.home())
    return {
        "ok": all(
            (
                master_state.exists(),
                args.state.exists(),
                bool(catalog),
                args.cache.exists(),
            )
        ),
        "master_state_present": master_state.exists(),
        "health_state_present": args.state.exists(),
        "health_state_mode": oct(args.state.stat().st_mode & 0o777)
        if args.state.exists()
        else None,
        "catalog_present": bool(catalog),
        "catalog_count": len(catalog),
        "cache_present": args.cache.exists(),
        "free_bytes": usage.free,
    }


def _device_profile_from_args(args: argparse.Namespace) -> DeviceProfile:
    profile_args: dict[str, str] = {}
    if getattr(args, "device_model", None) is not None:
        profile_args["model_name"] = str(args.device_model)
    if getattr(args, "device_alias", None) is not None:
        profile_args["alias"] = str(args.device_alias)
    if getattr(args, "country_code", None) is not None:
        profile_args["country_code"] = str(args.country_code)
    if getattr(args, "android_sdk", None) is not None:
        profile_args["android_sdk"] = str(args.android_sdk)
    if getattr(args, "android_release", None) is not None:
        profile_args["android_release"] = str(args.android_release)
    if getattr(args, "platform_version", None) is not None:
        profile_args["platform_version"] = str(args.platform_version)
    if getattr(args, "device_type", None) is not None:
        profile_args["device_type"] = str(args.device_type)

    try:
        return DeviceProfile(**profile_args)
    except ValueError as exc:
        raise UsageError(f"invalid device profile parameter: {exc}") from exc


def _validate_cli_args_early(args: argparse.Namespace) -> None:
    _device_profile_from_args(args)
    cmd = getattr(args, "command", "")
    if cmd == "sync":
        if getattr(args, "all_types", False) and getattr(args, "manifest_id", None):
            raise UsageError("cannot combine specific manifest_id with all_types")
    elif cmd == "read":
        if getattr(args, "page_size", 200) < 1 or getattr(args, "page_size", 200) > 1000:
            raise UsageError("page-size must be between 1 and 1000")
        if not getattr(args, "all", False) and (
            getattr(args, "limit", 20) < 1 or getattr(args, "limit", 20) > 10000
        ):
            raise UsageError("limit must be between 1 and 10000")
        _time_bounds(args)
    elif cmd in ("export", "export-all"):
        if getattr(args, "page_size", 200) < 1 or getattr(args, "page_size", 200) > 1000:
            raise UsageError("page-size must be between 1 and 1000")
        _time_bounds(args)
    elif cmd == "data":
        if getattr(args, "limit", 100) < 1 or getattr(args, "limit", 100) > 10000:
            raise UsageError("limit must be between 1 and 10000")
        if getattr(args, "offset", 0) < 0:
            raise UsageError("offset must be non-negative")
        _time_bounds(args)
    elif cmd in ("summary", "steps", "sleep", "heart-rate", "weight"):
        ZoneInfo(args.timezone)
        if cmd != "weight":
            _parse_day(getattr(args, "day", None), timezone=args.timezone)
    elif cmd == "analyze":
        query = getattr(args, "query", "").lower().replace("-", "_")
        _validate_analysis_options(args, query)
        _analysis_bounds(args)


def _service(
    client: httpx.Client, args: argparse.Namespace, store: StateStore
) -> SamsungHealthService:
    profile = _device_profile_from_args(args)
    return SamsungHealthService(
        store=store,
        master_state_path=_master_state_for_consumption(args.master_state),
        health_auth=HealthAuth(client),
        scsp=ScspIdentity(client, profile=profile),
    )


def _catalog(client: httpx.Client, args: argparse.Namespace) -> list[ManifestInfo]:
    manifests = HealthCache(args.cache).load()
    if not manifests:
        raise SamsungHealthCloudError("local Samsung Health manifest catalog is missing")
    return manifests


def _find_manifest(manifests: Iterable[ManifestInfo], manifest_id: str) -> ManifestInfo:
    for manifest in manifests:
        if manifest.manifest_id == manifest_id:
            return manifest
    raise SamsungHealthCloudError(f"manifest not found in catalog: {manifest_id}")


def _limited(records: Iterable[dict], limit: int | None) -> Iterator[dict]:
    yield from records if limit is None else islice(records, limit)


def _emit_records(records: Iterable[dict], output_format: str) -> None:
    for record in records:
        if output_format == "jsonl":
            print(json.dumps(record, ensure_ascii=False, sort_keys=True))
        else:
            print(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True))


def _time_bounds(args: argparse.Namespace) -> tuple[int | None, int | None]:
    since_ms = (
        parse_instant_ms(args.since, timezone=args.timezone)
        if getattr(args, "since", None)
        else None
    )
    until_ms = (
        parse_until_ms(args.until, timezone=args.timezone) if getattr(args, "until", None) else None
    )
    if since_ms is not None and until_ms is not None and since_ms > until_ms:
        raise ValueError("since must not be after until")
    return since_ms, until_ms


def _parse_day(value: str | None, timezone: str | ZoneInfo = "UTC") -> date:
    if value is None:
        tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
        return datetime.now(tz).date()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}, must be YYYY-MM-DD") from exc


def _selected_manifests(
    manifests: list[ManifestInfo], all_types: bool = False
) -> list[ManifestInfo]:
    if all_types:
        return manifests
    return [m for m in manifests if m.manifest_id in CORE_MANIFEST_IDS] or manifests


def _sync_cache(
    *,
    cache: HealthCache,
    data_client: CloudDataClient,
    cloud_authorization: str,
    manifests: list[ManifestInfo],
    force: bool = False,
    max_age_ms: int = 15 * 60 * 1000,
    run_id: str | None = None,
) -> dict:
    syncer = CacheSynchronizer(cache, data_client, cloud_authorization=cloud_authorization)
    return syncer.sync(
        manifests,
        force=force,
        max_age_ms=max_age_ms,
        run_id=run_id,
    )


def _report_from_cache(
    command: str, cache: HealthCache, day_value: str | None, timezone: str | ZoneInfo = "UTC"
) -> dict:
    tz = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    analytics = HealthAnalytics(cache, timezone=tz)
    day = _parse_day(day_value, timezone=tz)
    if command == "steps":
        return analytics.steps(day)
    if command == "sleep":
        return analytics.sleep(day)
    if command == "heart-rate":
        return analytics.heart_rate(day)
    if command == "weight":
        return analytics.latest_weight(until=day)
    if command == "summary":
        return analytics.summary(day)
    raise ValueError(f"unknown report command: {command}")


def _validate_analysis_options(args: argparse.Namespace, query: str) -> None:
    if args.latest and (args.period or args.since or args.until or args.all_history):
        raise ValueError("--latest cannot be combined with an interval selector")
    if (args.since or args.until) and args.period:
        raise ValueError("--period cannot be combined with --since/--until")
    if args.all_history and (args.period or args.since or args.until):
        raise ValueError("--all-history cannot be combined with an interval selector")
    if query in {"sleep", "night", "sleep_analysis"}:
        if args.period or args.since or args.until or args.all_history or args.compare:
            raise ValueError("sleep analysis only supports --latest")
        return
    if query in {"activity", "distance", "steps", "step_daily_trend"} and args.latest:
        raise ValueError("--latest is not supported for activity")
    if query in {"exercise", "workout"} and args.latest:
        raise ValueError("--latest is not supported for exercise")
    if (
        query
        not in {
            "activity",
            "distance",
            "steps",
            "step_daily_trend",
            "exercise",
            "workout",
        }
        and args.compare
    ):
        raise ValueError("--compare is only supported for activity and exercise")


def _analysis_bounds(args: argparse.Namespace) -> tuple[int, int]:
    if args.all_history:
        return 0, MAX_MS
    tz = (
        ZoneInfo(args.timezone)
        if isinstance(getattr(args, "timezone", None), str)
        else ZoneInfo("UTC")
    )
    if args.since or args.until:
        since_ms = parse_instant_ms(args.since, timezone=tz) if args.since else 0
        until_ms = parse_until_ms(args.until, timezone=tz) if args.until else MAX_MS
        if since_ms > until_ms:
            raise ValueError("since must not be after until")
        return since_ms, until_ms
    now = datetime.now(tz)
    return period_bounds(args.period or "week", now.date(), tz=tz)


def _analysis_report(
    args: argparse.Namespace, cache: HealthCache, manifests: list[ManifestInfo]
) -> dict:
    tz = (
        ZoneInfo(args.timezone)
        if isinstance(getattr(args, "timezone", None), str)
        else ZoneInfo("UTC")
    )
    engine = HealthAnalysisEngine(cache, timezone=tz)
    query = args.query.lower().replace("-", "_")
    _validate_analysis_options(args, query)
    if query in {"sleep", "night", "sleep_analysis"}:
        return engine.sleep_latest()
    if query in {"activity", "distance", "steps", "step_daily_trend"}:
        since_ms, until_ms = _analysis_bounds(args)
        result = engine.activity_interval(
            since_ms, until_ms, compare_previous=args.compare == "previous"
        )
        result["period"] = args.period or "week"
        return result
    since_ms, until_ms = _analysis_bounds(args)
    if query in {"exercise", "workout"}:
        result = engine.exercise(since_ms, until_ms)
        if args.compare == "previous" and since_ms > 0 and until_ms < MAX_MS:
            width = until_ms - since_ms + 1
            result["comparison_previous"] = engine.exercise(since_ms - width, until_ms - width)
        return result
    manifest = resolve_manifest(manifests, args.query)
    if args.latest:
        return engine.generic_latest(manifest.manifest_id)
    result = engine.generic(manifest.manifest_id, since_ms, until_ms)
    result.update({"since_ms": since_ms, "until_ms": until_ms})
    if args.compare == "previous" and since_ms > 0 and until_ms < MAX_MS:
        width = until_ms - since_ms + 1
        result["comparison_previous"] = engine.generic(
            manifest.manifest_id, since_ms - width, until_ms - width
        )
    return result


def _schema_report(cache: HealthCache, manifests: list[ManifestInfo], query: str | None) -> dict:
    if query:
        manifest = resolve_manifest(manifests, query)
        result = HealthAnalysisEngine(cache).generic(manifest.manifest_id, 0, MAX_MS)
        result["schema_revision"] = manifest.schema_revision
        return result
    observed = official_count = convention_count = apk_count = open_source_count = (
        manifests_with_records
    ) = 0
    per_manifest = []
    for manifest in manifests:
        inventory = cache.manifest_inventory(manifest.manifest_id)
        fields = inventory["fields"]
        if not fields:
            continue
        manifests_with_records += 1
        statuses = [
            (
                field_semantics(manifest.manifest_id, field)
                or {"provenance": {"status": "raw_observed"}}
            )["provenance"]["status"]
            for field in fields
        ]
        official = statuses.count("official_documentation")
        convention = statuses.count("official_schema_convention")
        apk = statuses.count("apk_decompiled")
        open_source = statuses.count("open_source")
        raw = statuses.count("raw_observed")
        observed += len(fields)
        official_count += official
        convention_count += convention
        apk_count += apk
        open_source_count += open_source
        per_manifest.append(
            {
                "manifest_id": manifest.manifest_id,
                "observed_fields": len(fields),
                "officially_documented_fields": official,
                "official_schema_convention_fields": convention,
                "apk_documented_fields": apk,
                "open_source_documented_fields": open_source,
                "raw_fallback_fields": raw,
                "ignored_fields": 0,
            }
        )
    raw_count = observed - official_count - convention_count - apk_count - open_source_count
    return {
        "catalog_manifests": len(manifests),
        "manifests_with_records": manifests_with_records,
        "observed_manifest_fields": observed,
        "officially_documented_manifest_fields": official_count,
        "official_schema_convention_manifest_fields": convention_count,
        "apk_documented_manifest_fields": apk_count,
        "open_source_documented_manifest_fields": open_source_count,
        "raw_fallback_manifest_fields": raw_count,
        "ignored_fields": 0,
        "coverage_percent": 100.0,
        "fallback_guarantee": "Every undocumented field is retained under its raw name and receives type-aware neutral statistics.",
        "manifests": per_manifest,
    }


def _export_all(
    *,
    data_client: CloudDataClient,
    exporter: JsonlExporter,
    manifests: list[ManifestInfo],
    cloud_authorization: str,
    output_dir: Path,
    page_size: int,
    e2ee_state: str,
    stop_on_error: bool,
    since_ms: int | None,
    until_ms: int | None,
) -> dict:
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    summary: dict[str, Any] = {
        "exported_manifests": 0,
        "failed_manifests": 0,
        "total_records": 0,
        "errors": [],
    }
    for manifest in manifests:
        out_file = output_dir / f"{manifest.manifest_id}.jsonl"
        try:
            res = exporter.export_manifest(
                data_client=data_client,
                manifest=manifest,
                cloud_authorization=cloud_authorization,
                output_path=out_file,
                page_size=page_size,
                e2ee_state=e2ee_state,
                since_ms=since_ms,
                until_ms=until_ms,
            )
            summary["exported_manifests"] += 1
            summary["total_records"] += res.record_count
        except Exception as exc:  # noqa: BLE001
            summary["failed_manifests"] += 1
            summary["errors"].append({"manifest_id": manifest.manifest_id, "error": str(exc)})
            if stop_on_error:
                break
    summary["error_count"] = len(summary["errors"])
    return summary


def _partial_result_exit(error_count: int) -> int:
    """Map an aggregate export/sync failure count to the public CLI contract."""
    return 0 if error_count == 0 else 6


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
    subprocess.run(  # nosec B603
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


def _dispatch(args: argparse.Namespace) -> tuple[Any, int]:
    if args.command != "sync":
        return _dispatch_inner(args)
    args.sync_run_id = ops_journal.new_run_id()
    started = time.monotonic()
    outcome = "error"
    result = None
    ops_journal.emit("sync", "started", run_id=args.sync_run_id)
    try:
        result, status = _dispatch_inner(args)
        outcome = "ok" if status == 0 else "partial"
        return result, status
    except (KeyboardInterrupt, SystemExit):
        outcome = "cancelled"
        raise
    finally:
        ops_journal.emit(
            "sync",
            "finished",
            run_id=args.sync_run_id,
            outcome=outcome,
            duration_ms=int((time.monotonic() - started) * 1000),
            **(
                {
                    "streams_ok": result["synced_manifests"],
                    "streams_failed": result["failed_manifests"],
                    "documents_received": result["fetched_records"],
                    "documents_written": result["written_records"],
                    "bytes_downloaded": result["downloaded_bytes"],
                }
                if isinstance(result, dict) and status in (0, 6)
                else {}
            ),
        )


def _dispatch_inner(args: argparse.Namespace) -> tuple[Any, int]:
    if args.command in ("types", "inventory", "schema") or getattr(args, "no_sync", False):
        cache = HealthCache(args.cache)
        with cache.publication_lock():
            return _dispatch_locked(args)
    if args.command in (
        "sync",
        "analyze",
        "data",
        "summary",
        "steps",
        "sleep",
        "heart-rate",
        "weight",
    ):
        cache = HealthCache(args.cache)
        with cache.sync_lock():
            return _dispatch_locked(args)
    return _dispatch_locked(args)


def _dispatch_locked(args: argparse.Namespace) -> tuple[Any, int]:
    if args.command == "install-handler":
        return install_account_handler(args.master_state), 0
    if args.command == "account-status":
        with AccountBootstrap(master_path=args.master_state) as account:
            return account.public_status(), 0
    if args.command in ("auth-start", "auth-complete"):
        with httpx.Client(timeout=30.0, follow_redirects=False) as client:
            account = AccountBootstrap(master_path=args.master_state, client=client)
            if args.command == "auth-start":
                return {"login_url": account.start(args.country, args.locale)}, 0
            return account.complete_from_file(resolve_redirect_path(args.master_state)), 0

    store = StateStore(args.state)
    if args.command == "status":
        return _status(store), 0
    if args.command == "doctor":
        doc = _doctor(args)
        return doc, 0 if doc["ok"] else 2
    if args.command == "cache-status":
        cache = HealthCache(args.cache)
        statuses = cache.all_sync_status()
        unavailable = [item for item in statuses if item["error"] == "unavailable: HTTP 404"]
        failures = [
            item for item in statuses if item["error"] and item["error"] != "unavailable: HTTP 404"
        ]
        return {
            "summary": cache.global_inventory(),
            "synced_manifests": len(statuses),
            "unavailable_manifests": len(unavailable),
            "failure_count": len(failures),
            "failures": failures,
        }, (0 if not failures else 6)

    if args.command in ("types", "inventory", "schema") or getattr(args, "no_sync", False):
        cache = HealthCache(args.cache)
        if args.command == "inventory" and not getattr(args, "query", None):
            return cache.global_inventory(), 0
        if args.command == "analyze" and args.query.lower().replace("-", "_") in {
            "sleep",
            "night",
            "sleep_analysis",
            "activity",
            "distance",
            "steps",
            "step_daily_trend",
            "exercise",
            "workout",
        }:
            return _analysis_report(args, cache, []), 0
        manifests = HealthCache(args.cache).load()
        if args.command == "types":
            return [
                asdict(item)
                for item in manifests
                if not getattr(args, "filter", "")
                or args.filter.lower() in item.manifest_id.lower()
            ], 0
        if args.command == "inventory":
            if getattr(args, "query", None):
                manifest = resolve_manifest(manifests, args.query)
                return cache.manifest_inventory(manifest.manifest_id), 0
            return cache.global_inventory(), 0
        if args.command == "schema":
            return _schema_report(cache, manifests, getattr(args, "query", None)), 0
        if args.command == "analyze":
            return _analysis_report(args, cache, manifests), 0
        if args.command in ("summary", "steps", "sleep", "heart-rate", "weight"):
            return _report_from_cache(
                args.command,
                cache,
                getattr(args, "day", None),
                timezone=getattr(args, "timezone", "UTC"),
            ), 0
        if args.command == "data":
            manifest = resolve_manifest(manifests, args.query)
            query_since = parse_instant_ms(args.since, timezone=args.timezone) if args.since else 0
            query_until = (
                parse_until_ms(args.until, timezone=args.timezone)
                if args.until
                else 9_223_372_036_854_775_807
            )
            if args.envelope:
                rows = cache.envelopes(
                    manifest.manifest_id,
                    since_ms=query_since,
                    until_ms=query_until,
                    limit=args.limit,
                    offset=args.offset,
                )
            else:
                raw_rows = cache.records(
                    manifest.manifest_id, since_ms=query_since, until_ms=query_until
                )
                rows = raw_rows[args.offset : args.offset + args.limit]
            return {
                "manifest_id": manifest.manifest_id,
                "offset": args.offset,
                "count": len(rows),
                "next_offset": args.offset + len(rows) if len(rows) == args.limit else None,
                "records": rows,
            }, 0

    if args.command == "manifests":
        manifests = HealthCache(args.cache).load()
        if args.manifests_command == "list":
            return [
                asdict(item)
                for item in manifests
                if args.filter.lower() in item.manifest_id.lower()
            ], 0
        if args.manifests_command == "export":
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"manifests": [asdict(item) for item in manifests]}, stream, indent=2)
                stream.write("\n")
            return {"output": str(args.output), "count": len(manifests)}, 0
        return asdict(_find_manifest(manifests, args.manifest_id)), 0

    with httpx.Client(timeout=90.0, follow_redirects=False) as client:
        state = _service(client, args, store).initialize()
        if args.command == "init":
            return _status(store), 0

        profile = _device_profile_from_args(args)
        max_download_mib = getattr(args, "max_download_mib", None)
        if max_download_mib is not None and max_download_mib < 1:
            raise UsageError("--max-download-mib must be positive")
        data_client = CloudDataClient(
            client,
            profile=profile,
            download_budget_bytes=max_download_mib * 1024**2
            if max_download_mib is not None
            else None,
        )
        if args.command == "documents":
            payload = data_client.list_documents(
                manifest_id=args.manifest_id,
                schema_revision=args.schema_revision,
                cloud_authorization=state.cloud_token,
                limit=args.limit,
                page_token=args.page_token,
            )
            return payload, 0

        manifests = _catalog(client, args)
        cache = HealthCache(args.cache)

        if args.command == "analyze":
            query = args.query.lower().replace("-", "_")
            if query in {"sleep", "night", "sleep_analysis"}:
                ids = {
                    "com.samsung.health.sleep",
                    "com.samsung.health.sleep_stage",
                    "com.samsung.health.heart_rate",
                    "com.samsung.health.oxygen_saturation",
                    "com.samsung.shealth.sleep_snoring",
                }
            elif query in {"activity", "distance", "steps", "step_daily_trend"}:
                ids = {"com.samsung.shealth.step_daily_trend"}
            elif query in {"exercise", "workout"}:
                ids = {"com.samsung.health.exercise"}
            else:
                ids = {resolve_manifest(manifests, args.query).manifest_id}
            selected = [item for item in manifests if item.manifest_id in ids]
            _sync_cache(
                cache=cache,
                data_client=data_client,
                cloud_authorization=state.cloud_token,
                manifests=selected,
                max_age_ms=15 * 60 * 1000,
            )
            return _analysis_report(args, cache, manifests), 0

        if args.command == "data":
            manifest = resolve_manifest(manifests, args.query)
            _sync_cache(
                cache=cache,
                data_client=data_client,
                cloud_authorization=state.cloud_token,
                manifests=[manifest],
            )
            query_since = parse_instant_ms(args.since, timezone=args.timezone) if args.since else 0
            query_until = (
                parse_until_ms(args.until, timezone=args.timezone)
                if args.until
                else 9_223_372_036_854_775_807
            )
            if args.envelope:
                rows = cache.envelopes(
                    manifest.manifest_id,
                    since_ms=query_since,
                    until_ms=query_until,
                    limit=args.limit,
                    offset=args.offset,
                )
            else:
                raw_rows = cache.records(
                    manifest.manifest_id, since_ms=query_since, until_ms=query_until
                )
                rows = raw_rows[args.offset : args.offset + args.limit]
            return {
                "manifest_id": manifest.manifest_id,
                "offset": args.offset,
                "count": len(rows),
                "next_offset": args.offset + len(rows) if len(rows) == args.limit else None,
                "records": rows,
            }, 0

        if args.command == "sync":
            selected = _selected_manifests(manifests, all_types=args.all_types)
            result = _sync_cache(
                cache=cache,
                data_client=data_client,
                cloud_authorization=state.cloud_token,
                manifests=selected,
                force=args.force,
                max_age_ms=0,
                run_id=args.sync_run_id,
            )
            result["downloaded_bytes"] = data_client.downloaded_bytes
            return result, (0 if result["failed_manifests"] == 0 else 6)

        if args.command in ("summary", "steps", "sleep", "heart-rate", "weight"):
            selected_ids = {
                "steps": (STEP_DAILY,),
                "sleep": (SLEEP,),
                "heart-rate": (HEART_RATE,),
                "weight": (WEIGHT,),
                "summary": CORE_MANIFEST_IDS,
            }[args.command]
            selected = [
                manifest
                for manifest in _selected_manifests(manifests)
                if manifest.manifest_id in selected_ids
            ]
            _sync_cache(
                cache=cache,
                data_client=data_client,
                cloud_authorization=state.cloud_token,
                manifests=selected,
            )
            return _report_from_cache(
                args.command,
                cache,
                getattr(args, "day", None),
                timezone=getattr(args, "timezone", "UTC"),
            ), 0

        if args.command == "read":
            manifest = _find_manifest(manifests, args.manifest_id)
            since_ms, until_ms = _time_bounds(args)
            if args.page_size < 1 or args.page_size > 1000 or (not args.all and args.limit < 1):
                raise UsageError("limits must be between 1 and 1000")
            records = data_client.iter_documents(
                manifest_id=manifest.manifest_id,
                schema_revision=manifest.schema_revision,
                cloud_authorization=state.cloud_token,
                page_size=args.page_size,
                e2ee_state=args.e2ee_state,
                start_time=since_ms,
                end_time=until_ms,
            )
            filtered = filter_records(records, since_ms=since_ms, until_ms=until_ms)
            lim = None if args.all else args.limit
            return list(islice(filtered, lim)), 0

        exporter = JsonlExporter()
        if args.command == "export":
            manifest = _find_manifest(manifests, args.manifest_id)
            since_ms, until_ms = _time_bounds(args)
            output = args.output or (DEFAULT_EXPORT_ROOT / f"{manifest.manifest_id}.jsonl")
            result = exporter.export_manifest(
                data_client=data_client,
                manifest=manifest,
                cloud_authorization=state.cloud_token,
                output_path=output,
                page_size=args.page_size,
                e2ee_state=args.e2ee_state,
                since_ms=since_ms,
                until_ms=until_ms,
            )
            return {
                "output": str(result.output_path),
                "records": result.record_count,
                "pages": result.page_count,
            }, 0

        since_ms, until_ms = _time_bounds(args)
        summary = _export_all(
            data_client=data_client,
            exporter=exporter,
            manifests=manifests,
            cloud_authorization=state.cloud_token,
            output_dir=args.output_dir,
            page_size=args.page_size,
            e2ee_state=args.e2ee_state,
            stop_on_error=args.stop_on_error,
            since_ms=since_ms,
            until_ms=until_ms,
        )
        return summary, _partial_result_exit(summary["error_count"])


def main(argv: list[str] | None = None) -> int:
    # Check for legacy alias usage
    prog_name = os.path.basename(sys.argv[0]) if sys.argv else "samsung-re-health"
    if "samsung-health-cloud" in prog_name:
        print(
            "Warning: 'samsung-health-cloud' CLI command is deprecated; please use 'samsung-re-health'.",
            file=sys.stderr,
        )
    elif "samsung-health" in prog_name and "samsung-re-health" not in prog_name:
        print(
            "Warning: 'samsung-health' CLI command is deprecated; please use 'samsung-re-health'.",
            file=sys.stderr,
        )

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    out_fmt = getattr(args, "output", "json")
    try:
        _validate_cli_args_early(args)
        data, exit_code = _dispatch(args)
        # Wrap in versioned JSON response envelope
        env = envelope(data)
        print(format_output(env, output_format=out_fmt))
        return exit_code
    except AuthenticationError as exc:
        err = error_envelope("auth_required", str(exc))
        print(format_output(err, output_format=out_fmt))
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except NetworkError as exc:
        err = error_envelope("network_error", str(exc))
        print(format_output(err, output_format=out_fmt))
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (StateError, PermissionError) as exc:
        err = error_envelope("state_error", str(exc))
        print(format_output(err, output_format=out_fmt))
        print(f"error: {exc}", file=sys.stderr)
        return 5
    except (UsageError, ValueError, KeyError, TypeError) as exc:
        err = error_envelope("invalid_arguments", str(exc))
        print(format_output(err, output_format=out_fmt))
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except httpx.HTTPError:
        err = error_envelope("network_error", "Samsung Health network request failed")
        print(format_output(err, output_format=out_fmt))
        print("error: Samsung Health network request failed", file=sys.stderr)
        return 4
    except SamsungHealthCloudError as exc:
        msg = str(exc).lower()
        if any(w in msg for w in ("token", "auth", "login", "credential", "master")):
            code_str = "auth_required"
            ret = 3
        elif any(w in msg for w in ("network", "http", "connect", "timeout")):
            code_str = "network_error"
            ret = 4
        elif any(w in msg for w in ("permission", "symlink", "owner")):
            code_str = "state_error"
            ret = 5
        else:
            code_str = "health_error"
            ret = 2
        err = error_envelope(code_str, str(exc))
        print(format_output(err, output_format=out_fmt))
        print(f"error: {exc}", file=sys.stderr)
        return ret
    except OSError as exc:
        err = error_envelope("filesystem_error", str(exc))
        print(format_output(err, output_format=out_fmt))
        print(f"error: {exc}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())

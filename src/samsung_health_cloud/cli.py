from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import asdict
from itertools import islice
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import httpx

from . import ops_journal
from .account_operations import account_status, complete_login, install_account_handler, start_login
from .account_operations import cli_doctor as _doctor
from .account_operations import health_status as _status
from .analytics import HEART_RATE, SLEEP, STEP_DAILY, WEIGHT
from .auth import SamsungHealthCloudError
from .cache import HealthCache
from .catalog import ManifestInfo
from .catalog_application import catalog_types, inventory
from .cli_parser import DEFAULT_EXPORT_ROOT, CliArgs, build_parser
from .cli_reports import (
    analysis_report,
    daily_report,
    parse_day,
    schema_report,
    validate_analysis_args,
)
from .cloud_operations import (
    DocumentOptions,
    ExportOptions,
    SessionOptions,
    SyncRun,
    export_all,
    online_session,
    read_documents,
    refresh_analysis,
    refresh_data,
    refresh_report,
    sync_selected,
)
from .data import CloudDataClient
from .exceptions import (
    AuthenticationError,
    NetworkError,
    StateError,
    UsageError,
)
from .exporter import JsonlExporter
from .filters import parse_instant_ms, parse_until_ms
from .local_operations import cache_operation, cache_status
from .models import DeviceProfile
from .schedule_policy import SYNC_POLICY
from .serialization import envelope, error_envelope, format_output
from .state import HealthState, StateStore
from .sync_control import connection_status
from .sync_control import request as sync_request
from .universal import resolve_manifest

CORE_MANIFEST_IDS = (STEP_DAILY, SLEEP, HEART_RATE, WEIGHT)
MAX_PAGE_SIZE = 1000
MAX_RECORD_LIMIT = 10000


def _device_profile_from_args(args: CliArgs) -> DeviceProfile:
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


def _validate_record_args(args: CliArgs, cmd: str) -> None:
    if (
        cmd in ("read", "export", "export-all")
        and not 1 <= getattr(args, "page_size", 200) <= MAX_PAGE_SIZE
    ):
        raise UsageError("page-size must be between 1 and 1000")
    if cmd == "read":
        if not getattr(args, "all", False) and (
            not 1 <= getattr(args, "limit", 20) <= MAX_RECORD_LIMIT
        ):
            raise UsageError("limit must be between 1 and 10000")
    elif cmd == "data":
        if not 1 <= getattr(args, "limit", 100) <= MAX_RECORD_LIMIT:
            raise UsageError("limit must be between 1 and 10000")
        if getattr(args, "offset", 0) < 0:
            raise UsageError("offset must be non-negative")
    _time_bounds(args)


def _validate_cli_args_early(args: CliArgs) -> None:
    _device_profile_from_args(args)
    cmd = getattr(args, "command", "")
    if cmd == "sync":
        if getattr(args, "all_types", False) and getattr(args, "manifest_id", None):
            raise UsageError("cannot combine specific manifest_id with all_types")
    elif cmd in ("read", "export", "export-all", "data"):
        _validate_record_args(args, cmd)
    elif cmd in ("summary", "steps", "sleep", "heart-rate", "weight"):
        ZoneInfo(args.timezone)
        if cmd != "weight":
            parse_day(getattr(args, "day", None), timezone=args.timezone)
    elif cmd == "analyze":
        validate_analysis_args(args)


def _find_manifest(manifests: Iterable[ManifestInfo], manifest_id: str) -> ManifestInfo:
    for manifest in manifests:
        if manifest.manifest_id == manifest_id:
            return manifest
    raise SamsungHealthCloudError(f"manifest not found in catalog: {manifest_id}")


def _limited(
    records: Iterable[dict[str, object]], limit: int | None
) -> Iterator[dict[str, object]]:
    yield from records if limit is None else islice(records, limit)


def _emit_records(records: Iterable[dict[str, object]], output_format: str) -> None:
    for record in records:
        if output_format == "jsonl":
            print(json.dumps(record, ensure_ascii=False, sort_keys=True))
        else:
            print(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True))


def _time_bounds(args: CliArgs) -> tuple[int | None, int | None]:
    since = cast(str | None, getattr(args, "since", None))
    until = cast(str | None, getattr(args, "until", None))
    since_ms = parse_instant_ms(since, timezone=args.timezone) if since else None
    until_ms = parse_until_ms(until, timezone=args.timezone) if until else None
    if since_ms is not None and until_ms is not None and since_ms > until_ms:
        raise ValueError("since must not be after until")
    return since_ms, until_ms


def _partial_result_exit(error_count: int) -> int:
    """Map an aggregate export/sync failure count to the public CLI contract."""
    return 0 if error_count == 0 else 6


def _dispatch(args: CliArgs) -> tuple[object, int]:
    if args.command != "sync":
        return _dispatch_inner(args)
    args.sync_run_id = ops_journal.new_run_id()
    started = time.monotonic()
    outcome = "error"
    result: object = None
    status: int | None = None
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
                    "streams_ok": cast(dict[str, object], result)["synced_manifests"],
                    "streams_failed": cast(dict[str, object], result)["failed_manifests"],
                    "documents_received": cast(dict[str, object], result)["fetched_records"],
                    "documents_written": cast(dict[str, object], result)["written_records"],
                    "bytes_downloaded": cast(dict[str, object], result)["downloaded_bytes"],
                }
                if isinstance(result, dict) and status in (0, 6)
                else {}
            ),
        )


def _dispatch_inner(args: CliArgs) -> tuple[object, int]:
    if args.command in ("types", "inventory", "schema") or getattr(args, "no_sync", False):
        mode = "read"
    elif args.command in (
        "sync",
        "analyze",
        "data",
        "summary",
        "steps",
        "sleep",
        "heart-rate",
        "weight",
    ):
        mode = "sync"
    else:
        return _dispatch_locked(args)
    with cache_operation(args.cache, mode) as cache:
        return _dispatch_locked(args, cache)


def _dispatch_locked(args: CliArgs, cache: HealthCache | None = None) -> tuple[object, int]:
    if args.command in ("install-handler", "account-status", "auth-start", "auth-complete"):
        return _account_command(args)
    store = StateStore(args.state)
    if args.command in ("status", "doctor"):
        if args.command == "status":
            result, exit_code = _status(store), 0
        else:
            result = _doctor(args.master_state, args.state, args.cache)
            exit_code = 0 if result["ok"] else 2
        return result, exit_code
    if args.command == "cache-status":
        return _cache_status(args)
    if args.command in ("types", "inventory", "schema") or getattr(args, "no_sync", False):
        return _local_command(args, cast(HealthCache, cache))
    if args.command == "manifests":
        return _manifest_command(args)
    return _online_command(args, store)


def _account_command(args: CliArgs) -> tuple[object, int]:
    if args.command == "install-handler":
        return install_account_handler(args.master_state), 0
    if args.command == "account-status":
        return account_status(args.master_state), 0
    if args.command == "auth-start":
        return {"login_url": start_login(args.master_state, args.country, args.locale)}, 0
    if args.command == "auth-complete":
        return complete_login(args.master_state), 0
    raise AssertionError(f"unexpected account command: {args.command}")


def _cache_status(args: CliArgs) -> tuple[object, int]:
    cache = HealthCache(args.cache)
    summary, statuses = cache_status(cache, statuses_first=True)
    unavailable = [item for item in statuses if item["error"] == "unavailable: HTTP 404"]
    failures = [
        item for item in statuses if item["error"] and item["error"] != "unavailable: HTTP 404"
    ]
    return {
        "summary": summary,
        "synced_manifests": len(statuses),
        "unavailable_manifests": len(unavailable),
        "failure_count": len(failures),
        "failures": failures,
    }, (0 if not failures else 6)


def _local_command(args: CliArgs, cache: HealthCache) -> tuple[object, int]:
    direct = _local_without_catalog(args, cache)
    if direct is not None:
        return direct
    manifests = cache.load()
    return _local_with_catalog(args, cache, manifests)


def _local_without_catalog(args: CliArgs, cache: HealthCache) -> tuple[object, int] | None:
    if args.command == "inventory" and not getattr(args, "query", None):
        return inventory(cache), 0
    if args.command == "analyze" and cast(str, args.query).lower().replace("-", "_") in {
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
        return analysis_report(args, cache, []), 0
    return None


def _local_with_catalog(
    args: CliArgs, cache: HealthCache, manifests: list[ManifestInfo]
) -> tuple[object, int]:
    if args.command == "types":
        return [asdict(item) for item in catalog_types(manifests, getattr(args, "filter", ""))], 0
    if args.command == "inventory":
        return inventory(cache, getattr(args, "query", None), manifests=manifests), 0
    if args.command == "schema":
        return schema_report(cache, manifests, getattr(args, "query", None)), 0
    if args.command == "analyze":
        return analysis_report(args, cache, manifests), 0
    if args.command in ("summary", "steps", "sleep", "heart-rate", "weight"):
        return daily_report(
            args.command,
            cache,
            getattr(args, "day", None),
            timezone=getattr(args, "timezone", "UTC"),
        ), 0
    if args.command == "data":
        return _cached_data(args, cache, resolve_manifest(manifests, cast(str, args.query))), 0
    raise AssertionError(f"unexpected local command: {args.command}")


def _cached_data(args: CliArgs, cache: HealthCache, manifest: ManifestInfo) -> dict[str, object]:
    query_since = parse_instant_ms(args.since, timezone=args.timezone) if args.since else 0
    query_until = (
        parse_until_ms(args.until, timezone=args.timezone)
        if args.until
        else 9_223_372_036_854_775_807
    )
    from .local_records import cached_records

    rows = cached_records(
        cache,
        manifest.manifest_id,
        {
            "since_ms": query_since,
            "until_ms": query_until,
            "limit": args.limit if args.envelope else -1,
            "offset": args.offset if args.envelope else 0,
            "envelope": args.envelope,
        },
    )
    if not args.envelope:
        rows = rows[args.offset : args.offset + args.limit]
    return {
        "manifest_id": manifest.manifest_id,
        "offset": args.offset,
        "count": len(rows),
        "next_offset": args.offset + len(rows) if len(rows) == args.limit else None,
        "records": rows,
    }


def _manifest_command(args: CliArgs) -> tuple[object, int]:
    manifests = HealthCache(args.cache).load()
    if args.manifests_command == "list":
        return [
            asdict(item) for item in manifests if args.filter.lower() in item.manifest_id.lower()
        ], 0
    if args.manifests_command == "export":
        fd = os.open(cast(Path, args.output), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"manifests": [asdict(item) for item in manifests]}, stream, indent=2)
            stream.write("\n")
        return {"output": str(args.output), "count": len(manifests)}, 0
    return asdict(_find_manifest(manifests, args.manifest_id)), 0


def _online_command(args: CliArgs, store: StateStore) -> tuple[object, int]:
    with online_session(
        store,
        args.master_state,
        _device_profile_from_args(args),
        SessionOptions(
            args.cache,
            getattr(args, "max_download_mib", None),
            data=args.command != "init",
            catalog=args.command not in ("init", "documents"),
        ),
    ) as (state, data_client, cache, manifests):
        if args.command == "init":
            return _status(store), 0
        data_client = cast(CloudDataClient, data_client)
        if args.command == "documents":
            payload = data_client.list_documents(
                manifest_id=args.manifest_id,
                schema_revision=args.schema_revision,
                cloud_authorization=state.cloud_token,
                limit=args.limit,
                page_token=args.page_token,
            )
            return payload, 0

        cache = cast(HealthCache, cache)
        manifests = cast(list[ManifestInfo], manifests)
        if args.command == "analyze":
            return _online_analysis(args, cache, manifests, data_client, state)
        if args.command in ("data", "sync"):
            handler = _online_data if args.command == "data" else _online_sync
            return handler(args, cache, manifests, data_client, state)
        if args.command in ("summary", "steps", "sleep", "heart-rate", "weight"):
            return _online_report(args, cache, manifests, data_client, state)
        return (
            _online_read(args, manifests, data_client, state)
            if args.command == "read"
            else _online_export(args, manifests, data_client, state)
        )


def _online_analysis(
    args: CliArgs,
    cache: HealthCache,
    manifests: list[ManifestInfo],
    data_client: CloudDataClient,
    state: HealthState,
) -> tuple[object, int]:
    refresh_analysis(cache, data_client, state.cloud_token, manifests, cast(str, args.query))
    return analysis_report(args, cache, manifests), 0


def _online_data(
    args: CliArgs,
    cache: HealthCache,
    manifests: list[ManifestInfo],
    data_client: CloudDataClient,
    state: HealthState,
) -> tuple[object, int]:
    manifest = refresh_data(cache, data_client, state.cloud_token, manifests, cast(str, args.query))
    return _cached_data(args, cache, manifest), 0


def _online_sync(
    args: CliArgs,
    cache: HealthCache,
    manifests: list[ManifestInfo],
    data_client: CloudDataClient,
    state: HealthState,
) -> tuple[object, int]:
    result = sync_selected(
        cache,
        data_client,
        state.cloud_token,
        manifests,
        run=SyncRun(args.all_types, args.force, args.sync_run_id),
    )
    return result, (0 if result["failed_manifests"] == 0 else 6)


def _online_report(
    args: CliArgs,
    cache: HealthCache,
    manifests: list[ManifestInfo],
    data_client: CloudDataClient,
    state: HealthState,
) -> tuple[object, int]:
    refresh_report(cache, data_client, state.cloud_token, manifests, args.command)
    return daily_report(
        args.command,
        cache,
        getattr(args, "day", None),
        timezone=getattr(args, "timezone", "UTC"),
    ), 0


def _online_read(
    args: CliArgs,
    manifests: list[ManifestInfo],
    data_client: CloudDataClient,
    state: HealthState,
) -> tuple[object, int]:
    manifest = _find_manifest(manifests, args.manifest_id)
    since_ms, until_ms = _time_bounds(args)
    if args.page_size < 1 or args.page_size > MAX_PAGE_SIZE or (not args.all and args.limit < 1):
        raise UsageError("limits must be between 1 and 1000")
    return read_documents(
        data_client,
        manifest,
        state.cloud_token,
        options=DocumentOptions(args.page_size, args.e2ee_state, since_ms, until_ms),
        limit=None if args.all else args.limit,
    ), 0


def _online_export(
    args: CliArgs,
    manifests: list[ManifestInfo],
    data_client: CloudDataClient,
    state: HealthState,
) -> tuple[object, int]:
    exporter = JsonlExporter()
    if args.command == "export":
        manifest = _find_manifest(manifests, args.manifest_id)
        since_ms, until_ms = _time_bounds(args)
        output = args.output or (DEFAULT_EXPORT_ROOT / f"{manifest.manifest_id}.jsonl")
        result = exporter.export_manifest(
            data_client=data_client,
            manifest=manifest,
            cloud_authorization=state.cloud_token,
            output_path=cast(Path, output),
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
    summary = export_all(
        data_client=data_client,
        exporter=exporter,
        manifests=manifests,
        cloud_authorization=state.cloud_token,
        options=ExportOptions(
            args.output_dir,
            DocumentOptions(args.page_size, args.e2ee_state, since_ms, until_ms),
            args.stop_on_error,
        ),
    )
    return summary, _partial_result_exit(cast(int, cast(dict[str, object], summary)["error_count"]))


def _dispatch_or_worker(args: CliArgs) -> tuple[object, int]:
    worker_socket = os.environ.get("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET")
    if args.command == "sync-status":
        status = None
        if worker_socket:
            with contextlib.suppress(OSError, ValueError):
                status = sync_request(worker_socket, "GET", "/sync/status")
        return {
            **(status or {}),
            "connection": connection_status(status, configured=bool(worker_socket)),
        }, 0
    if args.command == "sync" and worker_socket:
        _validate_worker_sync(args)
        try:
            data = sync_request(worker_socket, "POST", "/sync")
        except (OSError, ValueError) as exc:
            raise StateError("Sync worker is unavailable") from exc
        exit_code = 0
    else:
        data, exit_code = _dispatch(args)
    return data, exit_code


def _validate_worker_sync(args: CliArgs) -> None:
    if (
        args.force
        or not args.all_types
        or args.max_download_mib not in (None, SYNC_POLICY.max_download_mib)
    ):
        raise UsageError(
            f"Worker sync requires --all-types, a {SYNC_POLICY.max_download_mib} MiB budget, and no --force"
        )


def _warn_legacy_command() -> None:
    prog_name = Path(sys.argv[0]).name if sys.argv else "samsung-re-health"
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


def _health_error_code(exc: SamsungHealthCloudError) -> tuple[str, int]:
    msg = str(exc).lower()
    if any(w in msg for w in ("token", "auth", "login", "credential", "master")):
        return "auth_required", 3
    if any(w in msg for w in ("network", "http", "connect", "timeout")):
        return "network_error", 4
    if any(w in msg for w in ("permission", "symlink", "owner")):
        return "state_error", 5
    return "health_error", 2


def main(argv: list[str] | None = None) -> int:
    _warn_legacy_command()
    socket_path = os.environ.get("SAMSUNG_HEALTH_CLI_SOCKET")
    if socket_path:
        from .cli_rpc import request

        return request(socket_path, sys.argv[1:] if argv is None else argv)

    parser = build_parser()
    try:
        args = cast(CliArgs, parser.parse_args(argv, namespace=CliArgs()))
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    return _run_parsed(args)


def _run_parsed(args: CliArgs) -> int:
    out_fmt = getattr(args, "output", "json")
    try:
        _validate_cli_args_early(args)
        data, exit_code = _dispatch_or_worker(args)
        # Wrap in versioned JSON response envelope
        env = envelope(data)
        print(format_output(env, output_format=out_fmt))
        return exit_code
    except AuthenticationError as exc:
        code, message, result = "auth_required", str(exc), 3
    except NetworkError as exc:
        code, message, result = "network_error", str(exc), 4
    except (StateError, PermissionError) as exc:
        code, message, result = "state_error", str(exc), 5
    except (UsageError, ValueError, KeyError, TypeError) as exc:
        code, message, result = "invalid_arguments", str(exc), 2
    except httpx.HTTPError:
        code, message, result = "network_error", "Samsung Health network request failed", 4
    except SamsungHealthCloudError as exc:
        code, result = _health_error_code(exc)
        message = str(exc)
    except OSError as exc:
        code, message, result = "filesystem_error", str(exc), 5
    print(format_output(error_envelope(code, message), output_format=out_fmt))
    print(f"error: {message}", file=sys.stderr)
    return result


if __name__ == "__main__":
    raise SystemExit(main())

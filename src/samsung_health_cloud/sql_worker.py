from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

from .config import HealthConfig
from .exceptions import SamsungHealthError, UsageError
from .health_sql import validate_request

_TIMEOUT = 12
_MAX_RESPONSE = 64 * 1024


def run_query_worker(
    config: HealthConfig, *, sql: str, tables: list[str], since: str, until: str
) -> dict:
    validate_request(sql, tables, since, until)
    request = json.dumps(
        {
            "cache_path": str(config.cache_path),
            "timezone": str(config.timezone),
            "sql": sql,
            "tables": tables,
            "since": since,
            "until": until,
        }
    ).encode()
    try:
        process = subprocess.run(
            [sys.executable, "-m", "samsung_health_cloud.sql_worker"],
            input=request,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise UsageError("SQL query exceeded its time limit") from None
    except OSError:
        raise UsageError("SQL query worker could not start") from None
    if process.returncode or len(process.stdout) > _MAX_RESPONSE:
        raise UsageError("SQL query worker exceeded its resource limits or failed")
    try:
        response = json.loads(process.stdout)
        if not isinstance(response, dict):
            raise ValueError
        if "error" in response:
            raise UsageError(response["error"])
        if not isinstance(response.get("result"), dict):
            raise ValueError
        return response["result"]
    except (ValueError, TypeError, KeyError):
        raise UsageError("SQL query worker returned an invalid response") from None


def _limit_memory() -> sqlite3.Connection:
    try:
        import resource
    except ImportError:
        resource = None
    if resource is not None:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = 512 * 1024 * 1024
        if soft != resource.RLIM_INFINITY:
            limit = min(limit, soft)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    limiter = sqlite3.connect(":memory:")
    limiter.execute("PRAGMA hard_heap_limit=100663296")
    return limiter


def _main() -> None:
    from .health_sql import query

    try:
        with closing(_limit_memory()):
            request = json.load(sys.stdin)
            config = HealthConfig(
                cache_path=request.pop("cache_path"), timezone=request.pop("timezone")
            )
            result = query(config, **request)
            response = {"result": result}
    except UsageError as exc:
        response = {"error": str(exc)}
    except SamsungHealthError as exc:
        message = str(exc)
        response = {
            "error": message
            if message
            in {"SQL projection deadline exceeded", "SQL projection input budget exceeded"}
            else "SQL query worker failed"
        }
    except Exception:  # noqa: BLE001
        response = {"error": "SQL query worker exceeded its resource limits or failed"}
    encoded = json.dumps(response, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > _MAX_RESPONSE:
        encoded = b'{"error":"SQL query worker response exceeds its size limit"}'
    sys.stdout.buffer.write(encoded)


if __name__ == "__main__":
    _main()

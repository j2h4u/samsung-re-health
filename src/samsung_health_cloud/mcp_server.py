from __future__ import annotations

import argparse
import ipaddress
import os
import time
from pathlib import Path
from typing import cast

from . import ops_journal
from .config import HealthConfig
from .mcp_tools import SamsungHealthMcpServer, create_mcp_server, invoke_tool, list_registered_tools
from .mcp_transport import run_http_server, run_stdio_server

__all__ = [
    "SamsungHealthMcpServer",
    "create_mcp_server",
    "invoke_tool",
    "list_registered_tools",
    "main",
    "run_stdio_server",
]

MAX_PORT = 65535
HTTP_DEFAULT_PORT = 80


class _ServerArgs(argparse.Namespace):
    transport: str
    host: str | None
    port: int | None
    allowed_host: list[str]
    timezone: str | None
    master_state: Path | None
    state: Path | None
    cache: Path | None
    allow_records: bool
    allow_sync: bool
    sync_trigger_socket: str | None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="samsung-re-health-mcp",
        description="Unofficial reverse-engineered Samsung Health SDK, JSON CLI & MCP server",
    )
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", help="HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP bind port (default: 8000)")
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="Additional HTTP Host header value (include non-default port; repeatable)",
    )
    parser.add_argument(
        "--timezone",
        default=None,
        help="Timezone for dates and bounds (default: UTC or environment)",
    )
    parser.add_argument(
        "--master-state", type=Path, default=None, help="Override path to master credentials"
    )
    parser.add_argument("--state", type=Path, default=None, help="Override path to session state")
    parser.add_argument(
        "--cache",
        "--cache-db",
        dest="cache",
        type=Path,
        default=None,
        help="Override path to SQLite cache",
    )
    parser.add_argument(
        "--allow-records", action="store_true", help="Opt-in to enable raw record retrieval tool"
    )
    parser.add_argument(
        "--allow-sync", action="store_true", help="Opt-in to enable cloud synchronization tool"
    )
    parser.add_argument(
        "--sync-trigger-socket",
        default=os.environ.get("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET"),
        help="Opt-in to enable background refresh through a local Unix socket",
    )

    return parser


def _is_wildcard_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def _validate_http_options(parser: argparse.ArgumentParser, args: _ServerArgs) -> None:
    if args.transport == "stdio" and (
        any((args.host is not None, args.port is not None, args.allowed_host))
    ):
        parser.error("HTTP options require --transport streamable-http")
    if args.port is not None and not 1 <= args.port <= MAX_PORT:
        parser.error("--port must be between 1 and 65535")
    if args.host and not args.allowed_host and _is_wildcard_host(args.host):
        parser.error("a wildcard bind address requires --allowed-host")
    if any("*" in value for value in args.allowed_host):
        parser.error("--allowed-host requires an exact HTTP Host header value")


def _run_server(server: SamsungHealthMcpServer, args: _ServerArgs) -> int:
    if args.transport == "stdio":
        return run_stdio_server(server)
    host = args.host or "127.0.0.1"
    port = args.port or 8000
    authority = f"[{host}]" if ":" in host else host
    bind_host_header = authority if port == HTTP_DEFAULT_PORT else f"{authority}:{port}"
    return run_http_server(server, host, port, [bind_host_header, *args.allowed_host])


def main(argv: list[str] | None = None) -> int:
    import sys

    prog_name = Path(sys.argv[0]).name if sys.argv else "samsung-re-health-mcp"
    if "samsung-health-mcp" in prog_name and "samsung-re-health-mcp" not in prog_name:
        sys.stderr.write(
            "Warning: 'samsung-health-mcp' MCP command is deprecated; please use 'samsung-re-health-mcp'.\n"
        )

    parser = _parser()
    args = cast(_ServerArgs, parser.parse_args(argv, namespace=_ServerArgs()))
    _validate_http_options(parser, args)
    config = HealthConfig(
        master_state_path=args.master_state,
        state_path=args.state,
        cache_path=args.cache,
        timezone=args.timezone,
    )

    server = create_mcp_server(
        config=config,
        allow_records=args.allow_records,
        allow_sync=args.allow_sync,
        sync_trigger_socket=args.sync_trigger_socket,
    )

    run_id = ops_journal.new_run_id()
    start = time.monotonic()
    ops_journal.emit("mcp", "started", run_id=run_id)
    outcome = "cancelled"
    try:
        result = _run_server(server, args)
        outcome = "ok" if result == 0 else "error"
        return result
    except Exception:
        outcome = "error"
        raise
    finally:
        ops_journal.emit(
            "mcp",
            "finished",
            run_id=run_id,
            outcome=outcome,
            duration_ms=int((time.monotonic() - start) * 1000),
        )


if __name__ == "__main__":
    raise SystemExit(main())

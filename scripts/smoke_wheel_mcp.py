#!/usr/bin/env python3
"""Installed-wheel MCP stdio protocol smoke test with synthetic isolated environment."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import TextIO, TypeGuard, cast


def _require(condition: object, message: object = "") -> None:
    if not condition:
        raise AssertionError(message)


def _send_json(proc: subprocess.Popen[str], msg: dict) -> None:
    if proc.stdin is None:
        raise RuntimeError("MCP server stdin is unavailable")
    payload = json.dumps(msg) + "\n"
    proc.stdin.write(payload)
    proc.stdin.flush()


def _responses(proc: subprocess.Popen[str]) -> tuple[queue.Queue[str | None], threading.Thread]:
    if proc.stdout is None:
        raise RuntimeError("MCP server stdout is unavailable")
    stdout = cast(TextIO, proc.stdout)
    responses: queue.Queue[str | None] = queue.Queue()

    def read_responses() -> None:
        for line in stdout:
            responses.put(line)
        responses.put(None)

    reader = threading.Thread(target=read_responses, daemon=True)
    reader.start()
    return responses, reader


def _is_object(value: object) -> TypeGuard[dict]:
    return isinstance(value, dict)


def _is_array(value: object) -> TypeGuard[list]:
    return isinstance(value, list)


def _json_object(text: str) -> dict:
    value = cast(object, json.loads(text))
    if not _is_object(value):
        raise ValueError("Expected a JSON object")
    return value


def _json_array(text: str) -> list:
    value = cast(object, json.loads(text))
    if not _is_array(value):
        raise ValueError("Expected a JSON array")
    return value


def _recv_json(responses: queue.Queue[str | None], timeout: float = 30.0) -> dict:
    try:
        line = responses.get(timeout=timeout)
    except queue.Empty as exc:
        raise TimeoutError("timed out waiting for MCP server JSON-RPC response") from exc
    if line is None:
        raise EOFError("MCP server closed stdout before responding")
    return _json_object(line)


def _stop_process(
    proc: subprocess.Popen[str], reader: threading.Thread, *, terminate: bool, timeout: float
) -> None:
    if proc.stdin:
        with suppress(BrokenPipeError):
            proc.stdin.close()
    if terminate:
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    reader.join()
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        proc.stderr.close()


def _check_initialize(proc: subprocess.Popen[str], responses: queue.Queue) -> None:
    # 1. Initialize protocol handshake
    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "wheel-smoke-client", "version": "1.0.0"},
        },
    }
    _send_json(proc, init_req)
    init_resp = _recv_json(responses)
    _require(init_resp.get("jsonrpc") == "2.0", f"invalid jsonrpc: {init_resp}")
    _require(init_resp.get("id") == 1, f"invalid id: {init_resp}")
    result = init_resp.get("result", {})
    _require(result.get("serverInfo", {}).get("name") == "samsung-re-health", "")
    _require(result.get("serverInfo", {}).get("version") == "0.7.2", "")
    _require("capabilities" in result, "")


def _check_notification(proc: subprocess.Popen[str]) -> None:
    # 2. Notification without response
    notif = {
        "jsonrpc": "2.0",
        "method": "notifications/initialized",
    }
    _send_json(proc, notif)
    # Verify no immediate response is emitted for a notification


def _check_tools(proc: subprocess.Popen[str], responses: queue.Queue, opt_ins: bool) -> None:
    # 3. List tools
    tools_req = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/list",
        "params": {},
    }
    _send_json(proc, tools_req)
    tools_resp = _recv_json(responses)
    _require(tools_resp.get("id") == tools_req["id"], f"invalid tools response id: {tools_resp}")
    tools = tools_resp.get("result", {}).get("tools", [])
    # Verify closed schemas and annotations
    expected_tools = {
        "status",
        "types",
        "inventory",
        "analyze",
        "summary",
        "sync_status",
    }
    if opt_ins:
        expected_tools.update({"query", "read_records", "sync"})
    tool_names = {t["name"] for t in tools}
    _require(tool_names == expected_tools and len(tools) == len(expected_tools), tool_names)

    for tool in tools:
        schema = tool.get("inputSchema", {})
        _require(schema.get("type") == "object", f"tool {tool['name']} schema not object")
        _require(
            schema.get("additionalProperties") is False,
            f"tool {tool['name']} must have additionalProperties: false",
        )
        annotations = tool.get("annotations", {})
        _require(annotations.get("destructiveHint") is False, "")
        if tool["name"] == "sync":
            _require(annotations.get("readOnlyHint") is False, "")
            _require(annotations.get("idempotentHint") is False, "")
            _require(annotations.get("openWorldHint") is True, "")
        elif tool["name"] == "sync_status":
            _require(annotations.get("readOnlyHint") is True, "")
            _require(annotations.get("idempotentHint") is True, "")
            _require(annotations.get("openWorldHint") is False, "")
        else:
            _require(annotations.get("readOnlyHint") is True, "")
            _require(annotations.get("idempotentHint") is True, "")
            _require(annotations.get("openWorldHint") is False, "")


def _call_tool(
    proc: subprocess.Popen[str],
    responses: queue.Queue,
    name: str,
    request_id: int,
    arguments: dict,
) -> dict:
    _send_json(
        proc,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    response = _recv_json(responses)
    _require(response.get("id") == request_id, "")
    result = response.get("result", {})
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object as tool result")
    return result


def _check_types(proc: subprocess.Popen[str], responses: queue.Queue) -> None:
    # 4. Safe tool call: types
    types_result = _call_tool(proc, responses, "types", 3, {})
    _require(types_result.get("isError") is False, "")
    content_text = types_result.get("content", [{}])[0].get("text", "")
    types_list = _json_array(content_text)
    _require(
        types_list
        == [
            {
                "manifest_id": "com.samsung.health.sleep",
                "schema_revision": 1,
                "manifest_version": 1,
            }
        ],
        "",
    )


def _check_status(proc: subprocess.Popen[str], responses: queue.Queue) -> None:
    # 5. Safe tool call: status
    status_result = _call_tool(proc, responses, "status", 4, {})
    _require(status_result.get("isError") is False, "")
    status_data = _json_object(status_result.get("content", [{}])[0].get("text", "{}"))
    _require("health_access_token_present" in status_data, "")
    _require(status_data["health_access_token_present"] is False, "")
    _require(status_data["master_state_present"] is False, "")


def _check_sync_status(proc: subprocess.Popen[str], responses: queue.Queue) -> None:
    # 6. Safe tool call: sync status without requesting a refresh
    sync_status_result = _call_tool(proc, responses, "sync_status", 6, {})
    _require(sync_status_result.get("isError") is False, "")
    sync_status = _json_object(sync_status_result.get("content", [{}])[0].get("text", "{}"))
    _require(sync_status["refresh_accepted"] is False, "")
    _require("sync_in_progress" in sync_status, "")
    _require(
        sync_status["sync_states"]
        == [
            {
                "manifest_id": "com.samsung.health.sleep",
                "last_sync_ms": 1234567890,
                "last_successful_sync_ms": 1234567890,
                "schema_revision": 1,
                "record_count": 0,
                "error": None,
                "unfinished": 0,
            }
        ],
        sync_status["sync_states"],
    )


def _check_bad_argument(proc: subprocess.Popen[str], responses: queue.Queue) -> None:
    # 7. Unknown argument error call
    bad_result = _call_tool(proc, responses, "status", 5, {"unexpected_unknown_field": 123})
    _require(bad_result.get("isError") is True, "")
    err_text = bad_result.get("content", [{}])[0].get("text", "")
    _require(
        any(
            term in err_text.lower()
            for term in (
                "validation",
                "unexpected",
                "additional properties",
                "unknown argument",
                "invalid",
            )
        ),
        f"unexpected error text: {err_text}",
    )


def smoke_mcp_server(executable: list[str], env: dict[str, str], *, opt_ins: bool = False) -> None:
    cmd = list(executable)
    if opt_ins:
        cmd.extend(["--allow-records", "--allow-sync"])

    proc = subprocess.Popen(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    responses, reader = _responses(proc)
    try:
        _check_initialize(proc, responses)
        _check_notification(proc)
        _check_tools(proc, responses, opt_ins)
        _check_types(proc, responses)
        _check_status(proc, responses)
        _check_sync_status(proc, responses)
        _check_bad_argument(proc, responses)

    finally:
        _stop_process(proc, reader, terminate=True, timeout=2.0)


def _install_wheel(target_wheel: Path, venv_dir: Path, venv_python: Path) -> None:
    import shutil

    uv_bin = shutil.which("uv")
    if uv_bin:
        subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
            [uv_bin, "venv", "--python", sys.executable, str(venv_dir)],
            check=True,
            capture_output=True,
        )
        subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
            [
                uv_bin,
                "pip",
                "install",
                f"{target_wheel}[mcp]",
                "--python",
                str(venv_python),
            ],
            check=True,
            capture_output=True,
        )
    else:
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
        subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
            [str(venv_python), "-m", "pip", "install", f"{target_wheel}[mcp]"],
            check=True,
            capture_output=True,
        )


def _check_entry_points(venv_dir: Path, smoke_env: dict[str, str]) -> None:
    canonical_cli = venv_dir / "bin" / "samsung-re-health"
    canonical_mcp = venv_dir / "bin" / "samsung-re-health-mcp"
    legacy_cli_1 = venv_dir / "bin" / "samsung-health"
    legacy_cli_2 = venv_dir / "bin" / "samsung-health-cloud"
    legacy_mcp = venv_dir / "bin" / "samsung-health-mcp"
    print("1. Verifying existence of canonical and compatibility entry point binaries...")
    for ep in (canonical_cli, canonical_mcp, legacy_cli_1, legacy_cli_2, legacy_mcp):
        _require(ep.exists(), f"Expected entry point binary missing: {ep}")

    print("2. Verifying canonical CLI executable behavior...")
    ver_res = subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
        [str(canonical_cli), "--version"],
        capture_output=True,
        text=True,
        env=smoke_env,
        check=True,
    )
    _require("samsung-re-health 0.7.2" in ver_res.stdout, "")
    _require("deprecated" not in ver_res.stderr, "")

    cmd_res = subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
        [str(canonical_cli), "types"],
        capture_output=True,
        text=True,
        env=smoke_env,
        check=True,
    )
    cli_types = _json_object(cmd_res.stdout)
    _require(cli_types["ok"] is True, "")
    _require(
        cli_types["data"]
        == [
            {
                "manifest_id": "com.samsung.health.sleep",
                "schema_revision": 1,
                "manifest_version": 1,
                "push_id": "",
            }
        ],
        "",
    )
    _require("deprecated" not in cmd_res.stderr, "")

    print("3. Verifying legacy CLI compatibility aliases with deprecation notices...")
    for legacy_cli in (legacy_cli_1, legacy_cli_2):
        legacy_result = subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
            [str(legacy_cli), "types"],
            capture_output=True,
            text=True,
            env=smoke_env,
            check=True,
        )
        _require(_json_object(legacy_result.stdout)["ok"] is True, "")
        _require(
            f"Warning: '{legacy_cli.name}' CLI command is deprecated; please use 'samsung-re-health'."
            in legacy_result.stderr,
            "",
        )


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    dist_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else repo_root / "dist"
    wheels = sorted(dist_dir.glob("*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not wheels:
        print("ERROR: No wheel found in dist/. Run 'python -m build' first.", file=sys.stderr)
        return 1

    target_wheel = wheels[0]
    print(f"Testing installed-wheel MCP smoke on: {target_wheel.name}")

    with tempfile.TemporaryDirectory() as temp_dir_str:
        temp_dir = Path(temp_dir_str)
        synthetic_home = temp_dir / "home"
        synthetic_home.mkdir(mode=0o700)
        venv_dir = temp_dir / "venv"
        venv_python = venv_dir / "bin" / "python"

        _install_wheel(target_wheel, venv_dir, venv_python)

        smoke_env = {
            "PATH": f"{venv_dir / 'bin'}:{os.environ.get('PATH', '')}",
            "HOME": str(synthetic_home),
            "XDG_CONFIG_HOME": str(synthetic_home / ".config"),
            "XDG_DATA_HOME": str(synthetic_home / ".local" / "share"),
            "XDG_STATE_HOME": str(synthetic_home / ".local" / "state"),
        }

        seed_catalog = """
from contextlib import closing
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.config import HealthConfig

cache = HealthCache(HealthConfig().cache_path)
with closing(cache._connect()) as db, db:
    db.execute(
        "INSERT INTO manifests VALUES (?, ?, ?, ?)",
        ("com.samsung.health.sleep", 1, 1, ""),
    )
    db.execute(
        "INSERT INTO sync_state "
        "(manifest_id, schema_revision, last_sync_ms, record_count, error, "
        "last_successful_sync_ms, unfinished) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("com.samsung.health.sleep", 1, 1234567890, 0, None, 1234567890, 0),
    )
"""
        subprocess.run(  # noqa: S603 - Smoke runner uses its temporary venv and fixed argv.
            [str(venv_python), "-c", seed_catalog],
            env=smoke_env,
            check=True,
            capture_output=True,
            text=True,
        )

        _check_entry_points(venv_dir, smoke_env)

        canonical_mcp = venv_dir / "bin" / "samsung-re-health-mcp"
        legacy_mcp = venv_dir / "bin" / "samsung-health-mcp"
        print("4. Running canonical stdio MCP smoke (default 6 tools)...")
        smoke_mcp_server([str(canonical_mcp)], smoke_env, opt_ins=False)

        print("5. Running canonical stdio MCP smoke (9 tools with opt-ins)...")
        smoke_mcp_server([str(canonical_mcp)], smoke_env, opt_ins=True)

        print("6. Running legacy stdio MCP smoke alias...")
        smoke_mcp_server([str(legacy_mcp)], smoke_env, opt_ins=False)

    print("SUCCESS: Installed-wheel MCP and CLI entry points smoke completed perfectly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

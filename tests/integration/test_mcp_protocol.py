import base64
import gzip
import ipaddress
import json
import subprocess
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import cast

import pytest
from starlette.applications import Starlette

from conftest import seed_published_catalog
from samsung_health_cloud import HealthConfig
from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.mcp_server import (
    create_mcp_server,
    invoke_tool,
    list_registered_tools,
    main,
)
from samsung_health_cloud.record_output import redact_raw_records


def _object(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    assert all(isinstance(key, str) for key in value)
    return cast(dict[str, object], value)


def _array(value: object) -> list[object]:
    assert isinstance(value, list)
    return cast(list[object], value)


@pytest.mark.parametrize("mode", ["sync", "refresh", "refresh_env"])
def test_mcp_streamable_http_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str):
    import anyio
    import httpx
    from anyio.to_thread import run_sync

    tool_name = "sync" if mode == "sync" else "sync_status"
    if mode == "refresh_env":
        monkeypatch.setenv("SAMSUNG_HEALTH_SYNC_TRIGGER_SOCKET", "test")
    sync_started = Event()
    release_sync = Event()
    seed_published_catalog(tmp_path / "empty.sqlite3")

    def sync(_server: object, **_kwargs: object) -> dict[str, bool | str]:
        sync_started.set()
        return {"read_completed_during_sync": release_sync.wait(3), "run_id": "test-run"}

    async def exercise(app: Starlette) -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://health.test:8123",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client,
        ):

            async def request(
                method: str, params: dict[str, object], **headers: str
            ) -> httpx.Response:
                return await client.post(
                    "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                )

            init = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "synthetic-test", "version": "1.0"},
            }
            initialized = await request("initialize", init)
            assert initialized.json()["result"]["serverInfo"]["name"] == "samsung-re-health"
            assert (await request("initialize", init, Host="untrusted.test")).status_code == 421
            assert (
                await request("initialize", init, Origin="https://untrusted.test")
            ).status_code == 403
            tools_result = _object(
                _object(cast(object, (await request("tools/list", {})).json()))["result"]
            )
            names = {_object(tool)["name"] for tool in _array(tools_result["tools"])}
            assert names == {
                "status",
                "types",
                "inventory",
                "analyze",
                "summary",
                "sync_status",
                "read_records",
                "query",
            } | ({"sync"} if mode == "sync" else set())

            async def call_sync():
                response = await request(
                    "tools/call",
                    {"name": tool_name, "arguments": {} if mode == "sync" else {"refresh": True}},
                )
                assert response.json()["result"]["isError"] is False
                data = _object(
                    _object(_object(cast(object, response.json()))["result"])["structuredContent"]
                )
                assert (
                    data["read_completed_during_sync" if mode == "sync" else "refresh_accepted"]
                    is True
                )

            async with anyio.create_task_group() as group:
                group.start_soon(call_sync)
                try:
                    assert await run_sync(sync_started.wait, 3)
                    response = await request(
                        "tools/call",
                        {"name": "sync_status" if mode != "sync" else "types", "arguments": {}},
                    )
                    assert response.json()["result"]["isError"] is False
                finally:
                    release_sync.set()

    def run(app: Starlette, *, host: str, port: int) -> None:
        assert (host, port) == (str(ipaddress.IPv4Address(0)), 8123)
        anyio.run(exercise, app)

    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr(
        f"samsung_health_cloud.mcp_server.SamsungHealthMcpServer.{'_tool_sync' if mode == 'sync' else '_request_refresh'}",
        sync,
    )
    assert (
        main(
            [
                "--transport",
                "streamable-http",
                "--host",
                str(ipaddress.IPv4Address(0)),
                "--port",
                "8123",
                "--allowed-host",
                "health.test:8123",
                "--cache",
                str(tmp_path / "empty.sqlite3"),
                "--allow-records",
                *(
                    ["--allow-sync"]
                    if mode == "sync"
                    else ["--sync-trigger-socket", "test"]
                    if mode == "refresh"
                    else []
                ),
            ]
        )
        == 0
    )


@pytest.mark.parametrize(
    "host",
    [
        str(ipaddress.IPv6Address(0)),
        ipaddress.IPv6Address(0).exploded,
        str(ipaddress.IPv4Address(0)),
    ],
)
def test_mcp_wildcard_requires_allowed_host(host: str, capsys: pytest.CaptureFixture[str]):
    assert ipaddress.ip_address(host).is_unspecified
    with pytest.raises(SystemExit) as exc:
        main(["--transport", "streamable-http", "--host", str(host)])
    assert exc.value.code == 2
    assert "requires --allowed-host" in capsys.readouterr().err


@pytest.mark.parametrize(
    "host",
    ["localhost", "example.test", ipaddress.IPv4Address("127.0.0.1"), ipaddress.IPv6Address("::1")],
)
def test_mcp_non_wildcard_hosts_are_accepted(
    host: str | ipaddress.IPv4Address | ipaddress.IPv6Address, monkeypatch: pytest.MonkeyPatch
):
    assert isinstance(host, str) or not host.is_unspecified
    monkeypatch.setattr("samsung_health_cloud.mcp_server.create_mcp_server", lambda **_: object())
    monkeypatch.setattr("samsung_health_cloud.mcp_server.run_http_server", lambda *_: 0)
    assert main(["--transport", "streamable-http", "--host", str(host)]) == 0


def test_mcp_protocol_direct_call_policy(tmp_path: Path):
    cache_path = tmp_path / "empty.sqlite3"
    seed_published_catalog(cache_path)
    config = HealthConfig(cache_path=cache_path)
    server = create_mcp_server(config=config, allow_records=False, allow_sync=False)

    # 1. Test status call without network auth initialization
    status_res = invoke_tool(server, "status", {})
    assert status_res["ok"] is True
    assert "health_access_token_present" in _object(status_res["data"])

    # 2. Test types call
    types_res = invoke_tool(server, "types", {})
    assert types_res["ok"] is True
    assert isinstance(types_res["data"], list)
    assert len(types_res["data"]) >= 10

    # 3. Test input parameter validation on bounds/lengths
    bad_res = invoke_tool(server, "analyze", {"health_type": "a" * 200})
    assert bad_res["ok"] is False
    assert _object(bad_res["error"])["code"] in ("invalid_arguments", "usage_error")


def test_mcp_schemas_annotations_and_direct_validation_are_exact(tmp_path: Path):
    server = create_mcp_server(
        config=HealthConfig(cache_path=tmp_path / "empty.sqlite3"),
        allow_records=True,
        allow_sync=True,
    )
    tools = list_registered_tools(server)
    assert tools
    for tool in tools:
        assert tool["inputSchema"]["additionalProperties"] is False
        is_sync = tool["name"] == "sync"
        assert tool["annotations"] == {
            "readOnlyHint": not is_sync,
            "destructiveHint": False,
            "idempotentHint": not is_sync,
            "openWorldHint": is_sync,
        }

    wrong_type = invoke_tool(
        server,
        "read_records",
        {"manifest_id": "sleep", "limit": True},
    )
    assert wrong_type["ok"] is False
    assert _object(wrong_type["error"])["code"] == "invalid_arguments"
    unknown = invoke_tool(server, "status", {"unexpected": 1})
    assert unknown["ok"] is False
    assert _object(unknown["error"])["code"] == "invalid_arguments"


def test_raw_record_redaction_is_explicit_allowlist_and_fail_closed():
    [record] = redact_raw_records(
        [
            {
                "step_count": 12,
                "stage": "REM",
                "datauuid": "record-id",
                "latitude": 48.8,
                "url": "https://example.invalid/private",
                "path": "/private/file",
                "hardware": "device-model",
                "unknown_note": "private free text",
                "unknown_number": 42,
            }
        ]
    )
    assert record["step_count"] == 12
    assert record["stage"] == "REM"
    assert set(record) == {
        "step_count",
        "stage",
        "datauuid",
        "latitude",
        "url",
        "path",
        "hardware",
        "unknown_note",
        "unknown_number",
    }
    assert all(
        value == "[REDACTED]" for key, value in record.items() if key not in {"step_count", "stage"}
    )


def test_hrv_intervals_are_bounded_typed_and_private(tmp_path: Path):
    def encode(data: bytes) -> str:
        return base64.b64encode(gzip.compress(data)).decode()

    payload = encode(
        json.dumps(
            [
                {
                    "start_time": 1700000000000,
                    "end_time": 1700000060000,
                    "rmssd": 21.5,
                    "sdnn": 30,
                    "device_id": "private",
                }
            ]
        ).encode()
    )

    manifest = "com.samsung.health.hrv"
    cache = HealthCache(tmp_path / "cache")
    with closing(cache._connect()) as db, db:
        db.execute("INSERT INTO manifests VALUES (?, 0, 1, '')", (manifest,))
    cache.upsert_documents(
        manifest,
        [{"data": {"datauuid": "private", "start_time": 1700000000000, "binning_data": payload}}],
    )
    server = create_mcp_server(config=HealthConfig(cache_path=cache.path), allow_records=True)
    result = invoke_tool(server, "read_records", {"manifest_id": "hrv", "limit": 1})
    assert result["ok"]
    assert _object(result["data"])["next_offset"] == 1
    assert _object(result["data"])["records"] == [
        {
            "datauuid": "[REDACTED]",
            "start_time": 1700000000000,
            "binning_data": "[REDACTED]",
            "hrv_intervals": [
                {"start_time": 1700000000000, "end_time": 1700000060000, "rmssd": 21.5, "sdnn": 30}
            ],
        }
    ]
    assert "hrv_intervals" not in redact_raw_records([{"binning_data": payload}])[0]
    for bad in (
        "invalid!",
        encode(b"["),
        encode(b" " * (32 * 1024 + 1)),
        encode(b'[{"start_time":1,"end_time":2,"rmssd":NaN,"sdnn":1}]'),
        encode(b'[{"start_time":true,"end_time":2,"rmssd":1,"sdnn":1}]'),
    ):
        assert redact_raw_records([{"binning_data": bad}], hrv=True) == [
            {"binning_data": "[REDACTED]", "hrv_intervals": None}
        ]


def test_mcp_call_tool_result_structured_content_contract(tmp_path: Path):
    import json

    from mcp.types import CallToolResult, TextContent

    cache_path = tmp_path / "empty.sqlite3"
    seed_published_catalog(cache_path)
    config = HealthConfig(cache_path=cache_path)
    server = create_mcp_server(config=config)

    # 1. Test dict payload (status)
    status_res = invoke_tool(server, "status", {})
    payload_status = status_res.get("data") if status_res["ok"] else status_res["error"]
    res_status = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload_status, sort_keys=True))],
        structured_content=payload_status if isinstance(payload_status, dict) else None,
        is_error=not status_res["ok"],
    )
    assert res_status.is_error is False
    assert isinstance(cast(object, res_status.structured_content), dict)

    # 2. Test list payload (types) - must not crash with Pydantic validation error
    types_res = invoke_tool(server, "types", {})
    payload_types = types_res.get("data") if types_res["ok"] else types_res["error"]
    assert isinstance(payload_types, list)
    res_types = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload_types, sort_keys=True))],
        structured_content=payload_types if isinstance(payload_types, dict) else None,
        is_error=not types_res["ok"],
    )
    assert res_types.is_error is False
    assert cast(object, res_types.structured_content) is None


def _check_stdio_handshake(proc: subprocess.Popen[str]) -> None:
    assert proc.stdin is not None and proc.stdout is not None
    # Initialize
    proc.stdin.write(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test-stdio", "version": "1.0"},
                },
            }
        )
        + "\n"
    )
    proc.stdin.flush()
    init_resp = _object(
        _object(cast(object, json.loads(cast(str, proc.stdout.readline()))))["result"]
    )
    assert _object(init_resp["serverInfo"])["name"] == "samsung-re-health"
    assert _object(init_resp["serverInfo"])["version"] == "0.7.2"
    assert "Samsung Health" in cast(str, init_resp["instructions"])

    # Notification
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    proc.stdin.flush()

    # Tools list
    proc.stdin.write(
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
    )
    proc.stdin.flush()
    tools_resp = _object(
        _object(cast(object, json.loads(cast(str, proc.stdout.readline()))))["result"]
    )
    tools = _array(tools_resp["tools"])
    assert len(tools) == 6
    for item in tools:
        tool = _object(item)
        assert _object(tool["inputSchema"])["additionalProperties"] is False
        assert _object(tool["annotations"])["readOnlyHint"] is True
        assert _object(tool["annotations"])["destructiveHint"] is False
        assert _object(tool["annotations"])["idempotentHint"] is True
        assert _object(tool["annotations"])["openWorldHint"] is False


def test_mcp_stdio_handshake_synthetic_home(tmp_path: Path):
    import json
    import os
    import subprocess
    import sys

    synthetic_home = tmp_path / "synthetic_home"
    synthetic_home.mkdir(mode=0o700)
    cache_path = synthetic_home / ".local" / "share" / "samsung-health-cloud" / "health.sqlite3"
    seed_published_catalog(cache_path)
    smoke_env = {
        **os.environ,
        "HOME": str(synthetic_home),
        "XDG_CONFIG_HOME": str(synthetic_home / ".config"),
        "XDG_DATA_HOME": str(synthetic_home / ".local" / "share"),
        "XDG_STATE_HOME": str(synthetic_home / ".local" / "state"),
        "SAMSUNG_ACCOUNT_MASTER_STATE": str(
            synthetic_home / ".config" / "samsung-account" / "master.json"
        ),
        "SAMSUNG_HEALTH_STATE": str(
            synthetic_home / ".local" / "state" / "samsung-health-cloud" / "state.json"
        ),
        "SAMSUNG_HEALTH_CACHE": str(cache_path),
    }

    proc: subprocess.Popen[str] = subprocess.Popen(
        [sys.executable, "-m", "samsung_health_cloud.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=smoke_env,
    )

    try:
        assert proc.stdin is not None and proc.stdout is not None
        _check_stdio_handshake(proc)

        # Tools call: types
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "types", "arguments": {}},
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        types_resp = _object(
            _object(cast(object, json.loads(cast(str, proc.stdout.readline()))))["result"]
        )
        assert types_resp["isError"] is False
        content = _object(_array(types_resp["content"])[0])["text"]
        assert isinstance(content, str)
        types_list = _array(cast(object, json.loads(content)))
        assert len(types_list) >= 10

        # Tools call: invalid argument
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "status",
                        "arguments": {"invalid_extra": 1},
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        bad_resp = _object(
            _object(cast(object, json.loads(cast(str, proc.stdout.readline()))))["result"]
        )
        assert bad_resp["isError"] is True

    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def test_private_mcp_backend_accepts_only_tool_requests(monkeypatch: pytest.MonkeyPatch):
    import anyio
    import httpx

    from samsung_health_cloud import mcp_backend

    monkeypatch.setattr(
        mcp_backend, "invoke_tool", lambda _server, name, _arguments: {"ok": True, "data": name}
    )

    async def exercise():
        transport = httpx.ASGITransport(app=mcp_backend.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            result = await client.post("/tool", json={"name": "status", "arguments": {}})
            assert result.json() == {"ok": True, "data": "status"}
            invalid = await client.post(
                "/tool", json={"name": "status", "arguments": {}, "extra": 1}
            )
            assert invalid.status_code == 400
            administrative = await client.post("/cli", json={})
            assert administrative.status_code == 404

    anyio.run(exercise)

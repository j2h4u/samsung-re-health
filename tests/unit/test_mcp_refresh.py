import pathlib
import socket
from threading import Thread

import pytest

from conftest import seed_published_catalog
from samsung_health_cloud import HealthConfig
from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool, list_registered_tools


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix socket protocol")
@pytest.mark.parametrize(
    "reply, accepted",
    [
        (b'HTTP/1.0 202 Accepted\r\nContent-Length: 16\r\n\r\n{"run_id":"abc"}', True),
        (b"secret\n", False),
        (b"HTTP/1.0 202 OK\r\nContent-Length: 2\r\n\r\n{}", False),
    ],
)
def test_refresh_socket_protocol(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reply: bytes, accepted: bool
):
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path("request.sock")
    cache = tmp_path / "cache.sqlite3"
    seed_published_catalog(cache)
    server = create_mcp_server(config=HealthConfig(cache_path=cache), sync_trigger_socket=path)
    tool = next(t for t in list_registered_tools(server) if t["name"] == "sync_status")
    assert tool["inputSchema"]["additionalProperties"] is False
    assert tool["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(5)

        def serve() -> None:
            with listener.accept()[0] as connection:
                connection.recv(4096)
                connection.sendall(reply)

        thread = Thread(target=serve)
        thread.start()
        result = invoke_tool(server, "sync_status", {"refresh": True})
        thread.join()
    assert result["ok"] is accepted
    if accepted:
        data = result["data"]
        assert isinstance(data, dict)
        assert data["refresh_accepted"] is True
        assert "sync_in_progress" in data
        assert "sync_states" in data
    else:
        assert "secret" not in str(result)
    assert not invoke_tool(server, "sync_status", {"force": True})["ok"]


def test_refresh_socket_failure_and_timeout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    server = create_mcp_server(sync_trigger_socket=tmp_path / "missing")
    result = invoke_tool(server, "sync_status", {"refresh": True})
    assert not result["ok"]
    assert str(tmp_path) not in str(result)

    class TimeoutSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def settimeout(self, value: float) -> None:
            pass

        def close(self) -> None:
            pass

        def connect(self, _path: str):
            raise TimeoutError("private detail")

    monkeypatch.setattr(socket, "socket", lambda *_args: TimeoutSocket())
    result = invoke_tool(server, "sync_status", {"refresh": True})
    assert not result["ok"]
    assert "private detail" not in str(result)


def test_sync_status_read_only_without_trigger(tmp_path: pathlib.Path):
    cache = tmp_path / "cache.sqlite3"
    seed_published_catalog(cache)
    server = create_mcp_server(config=HealthConfig(cache_path=cache))
    tool = next(t for t in list_registered_tools(server) if t["name"] == "sync_status")
    assert tool["annotations"]["readOnlyHint"] is True
    result = invoke_tool(server, "sync_status", {})
    assert result["ok"]
    data = result["data"]
    assert isinstance(data, dict)
    assert data["refresh_accepted"] is False
    assert data["sync_in_progress"] is False
    assert not invoke_tool(server, "sync_status", {"refresh": True})["ok"]
    assert not invoke_tool(server, "sync_status", {"refresh": 1})["ok"]

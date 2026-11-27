import socket
from threading import Thread

import pytest

from samsung_health_cloud.mcp_server import create_mcp_server, invoke_tool, list_registered_tools


@pytest.mark.parametrize(
    "reply, accepted", [(b"accepted\n", True), (b"secret\n", False), (b"accepted\nextra", False)]
)
def test_refresh_socket_protocol(tmp_path, reply, accepted):
    path = tmp_path / "request.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen()

    def serve():
        with listener, listener.accept()[0] as connection:
            connection.sendall(reply)

    thread = Thread(target=serve)
    thread.start()
    server = create_mcp_server(sync_trigger_socket=path)
    tool = next(t for t in list_registered_tools(server) if t["name"] == "samsung_health_refresh")
    assert tool["inputSchema"]["additionalProperties"] is False
    assert tool["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    }
    result = invoke_tool(server, "samsung_health_refresh", {})
    thread.join()
    assert result["ok"] is accepted
    if accepted:
        assert result["data"] == {"status": "accepted"}
    else:
        assert "secret" not in str(result)
    assert not invoke_tool(server, "samsung_health_refresh", {"force": True})["ok"]


def test_refresh_socket_failure_and_timeout(tmp_path, monkeypatch):
    server = create_mcp_server(sync_trigger_socket=tmp_path / "missing")
    result = invoke_tool(server, "samsung_health_refresh", {})
    assert not result["ok"]
    assert str(tmp_path) not in str(result)

    class TimeoutSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, value):
            pass

        def connect(self, path):
            raise TimeoutError("private detail")

    monkeypatch.setattr(socket, "socket", lambda *_args: TimeoutSocket())
    result = invoke_tool(server, "samsung_health_refresh", {})
    assert not result["ok"]
    assert "private detail" not in str(result)

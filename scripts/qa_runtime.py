"""Build an isolated image and exercise its installed MCP server."""

import json
import os
import subprocess
import uuid

from scripts.smoke_wheel_mcp import _recv_json, _responses, _send_json


def main() -> None:
    identifier = uuid.uuid4().hex
    image = f"samsung-re-health-qa:{identifier}"
    container = f"samsung-re-health-qa-{identifier}"
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG")
        if key in os.environ
    }
    try:
        subprocess.run(["docker", "build", "--tag", image, "."], env=env, check=True)
        proc = subprocess.Popen(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                container,
                "-i",
                "--network",
                "none",
                "--entrypoint",
                "samsung-re-health-mcp",
                image,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        responses, reader = _responses(proc)
        try:
            _send_json(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "qa", "version": "1"},
                    },
                },
            )
            if _recv_json(responses)["result"]["serverInfo"]["name"] != "samsung-re-health":
                raise RuntimeError("Container MCP initialization returned an unexpected server")
            _send_json(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            _send_json(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            if {tool["name"] for tool in _recv_json(responses)["result"]["tools"]} != {
                "status",
                "types",
                "inventory",
                "analyze",
                "summary",
                "sync_status",
            }:
                raise RuntimeError("Container MCP tool inventory differs from the expected tools")
            _send_json(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "status", "arguments": {}},
                },
            )
            status = _recv_json(responses)["result"]
            if status["isError"]:
                raise RuntimeError("Container MCP status call failed")
            if json.loads(status["content"][0]["text"])["health_access_token_present"] is not False:
                raise RuntimeError("Container MCP status unexpectedly reports an access token")
        finally:
            if proc.stdin:
                proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
    finally:
        subprocess.run(
            ["docker", "rm", "--force", container], env=env, check=False, capture_output=True
        )
        subprocess.run(["docker", "image", "rm", image], env=env, check=False)


if __name__ == "__main__":
    main()

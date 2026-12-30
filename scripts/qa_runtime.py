"""Exercise the production Compose service with synthetic, isolated resources."""

import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
COMMAND = ["/usr/bin/supervisord", "-n", "-c", "/etc/supervisor/samsung-health.conf"]
TARGETS = {
    "data": "/data/.local",
    "account": "/data/.config/samsung-account",
    "journal": "/run/samsung-health-journal",
    "sync": "/run/samsung-health-sync",
    "auth": "/run/samsung-manifest.env",
    "sources": "/sources",
    "state": "/state",
}


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object in Compose configuration")
    return cast("dict[str, object]", value)


def validate(config: dict[str, object], project: str, fixture: Path) -> None:
    """Refuse to start or remove resources unless the rendered config is isolated."""
    services = mapping(config.get("services"))
    if config.get("name") != project or set(services) != {"samsung-health"}:
        raise ValueError("unexpected Compose services")
    service = mapping(services["samsung-health"])
    if service.get("container_name") != project or service.get("image") != f"{project}:local":
        raise ValueError("unexpected container or image")
    forbidden = (
        "ports",
        "network_mode",
        "env_file",
        "privileged",
        "devices",
        "pid",
        "ipc",
        "uts",
        "profiles",
        "volumes_from",
        "cap_add",
        "security_opt",
        "extra_hosts",
    )
    if service.get("build") != {"context": str(ROOT), "dockerfile": "Dockerfile"}:
        raise ValueError("unexpected build configuration")
    if service.get("command") != COMMAND or any(service.get(key) for key in forbidden):
        raise ValueError("unexpected command or unsafe service configuration")
    if set(mapping(service.get("networks"))) != {"isolated"}:
        raise ValueError("unexpected service networks")
    networks = mapping(config.get("networks"))
    network = mapping(networks.get("isolated"))
    if set(networks) != {"isolated"} or network.get("internal") is not True:
        raise ValueError("network must be internal")
    if network.get("driver") not in (None, "bridge") or network.get("driver_opts"):
        raise ValueError("unexpected network driver")
    if network.get("external") or network.get("name") != project:
        raise ValueError("unexpected network name")
    validate_mounts(config, service, project, fixture)
    if config.get("secrets") or config.get("configs"):
        raise ValueError("unexpected external resources")


def validate_mounts(
    config: dict[str, object], service: dict[str, object], project: str, fixture: Path
) -> None:
    volumes = mapping(config.get("volumes"))
    names = set(TARGETS) - {"auth"}
    if set(volumes) != names or any(
        mapping(volumes[name]).get("name") != f"{project}-{name}"
        or mapping(volumes[name]).get("external")
        or mapping(volumes[name]).get("driver_opts")
        for name in names
    ):
        raise ValueError("unexpected volumes")
    mounts_value = service.get("volumes")
    if not isinstance(mounts_value, list):
        raise ValueError("unexpected mounts")
    mounts = [mapping(mount) for mount in cast("list[object]", mounts_value)]
    expected = {(name, target, "volume") for name, target in TARGETS.items() if name != "auth"}
    expected.add((str(fixture / "auth"), TARGETS["auth"], "bind"))
    actual = {(mount.get("source"), mount.get("target"), mount.get("type")) for mount in mounts}
    if actual != expected or len(mounts) != len(expected):
        raise ValueError("unexpected mounts")
    if not next(m for m in mounts if m.get("target") == TARGETS["auth"]).get("read_only"):
        raise ValueError("fixture authorization file must be read only")


def render_compose(compose: list[str], env: dict[str, str]) -> dict[str, object]:
    rendered = subprocess.run(
        [*compose, "config", "--no-env-resolution", "--format", "json"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return mapping(cast("object", json.loads(rendered.stdout)))


def wait_for_health(project: str, expected: str, env: dict[str, str]) -> None:
    deadline = time.monotonic() + 120
    observed = ""
    while time.monotonic() < deadline:
        observed = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Health.Status}}", project],
            env=env,
            text=True,
            timeout=60,
        ).strip()
        if observed == expected:
            return
        time.sleep(0.5)
    raise AssertionError(f"Expected Docker health {expected}, observed {observed}")


def exercise_cloud_health(compose: list[str], project: str, env: dict[str, str]) -> None:
    command = [*compose, "exec", "-T", "--user", "1000:1000", "samsung-health", "python", "-c"]
    cases = (
        ("error", "20", "healthy"),
        ("error", "0", "unhealthy"),
        ("timeout", "0", "unhealthy"),
        ("partial", "0", "healthy"),
    )
    for outcome, minutes_ago, expected in cases:
        subprocess.run(
            [*command, SET_SYNC_RESULT, outcome, minutes_ago], cwd=ROOT, env=env, check=True
        )
        if minutes_ago == "20":
            time.sleep(4)  # Let Docker run its 1-second check three times after the first failure.
        wait_for_health(project, expected, env)
        subprocess.run([*command, EXERCISE, expected], cwd=ROOT, env=env, check=True)
    print("Docker tolerated one cloud failure, detected a sustained outage, and recovered")


def main() -> None:
    project = f"samsung-health-qa-{uuid.uuid4().hex}"
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG")
        if key in os.environ
    }
    with tempfile.TemporaryDirectory(prefix="samsung-health-qa-") as directory:
        fixture = Path(directory)
        fixture.chmod(0o755)
        auth = fixture / "auth"
        auth.write_text("")
        auth.chmod(0o644)
        base = ["docker", "compose", "--env-file", "/dev/null"]
        source_config = render_compose([*base, "-f", str(ROOT / "compose.yaml")], env)
        service = mapping(mapping(source_config["services"])["samsung-health"])
        mapping(service["healthcheck"]).update({"interval": "1s", "start_period": "180s"})
        service.update(
            {
                "container_name": project,
                "image": f"{project}:local",
                "networks": {"isolated": {}},
                "volumes": [
                    {"type": "volume", "source": name, "target": target}
                    for name, target in TARGETS.items()
                    if name != "auth"
                ]
                + [
                    {
                        "type": "bind",
                        "source": str(auth),
                        "target": TARGETS["auth"],
                        "read_only": True,
                    }
                ],
            }
        )
        config = {
            "name": project,
            "services": {"samsung-health": service},
            "networks": {"isolated": {"name": project, "internal": True}},
            "volumes": {name: {"name": f"{project}-{name}"} for name in TARGETS if name != "auth"},
        }
        file = fixture / "compose.json"
        file.write_text(json.dumps(config))
        compose = [*base, "-p", project, "-f", str(file)]
        validate(render_compose(compose, env), project, fixture)
        try:
            subprocess.run([*compose, "build"], cwd=ROOT, env=env, check=True)
            directories = [target for name, target in TARGETS.items() if name != "auth"]
            subprocess.run(
                [
                    *compose,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "--user",
                    "root",
                    "--entrypoint",
                    "python",
                    "samsung-health",
                    "-c",
                    INIT_FIXTURE,
                    *directories,
                ],
                cwd=ROOT,
                env=env,
                check=True,
            )
            subprocess.run(
                [*compose, "up", "-d", "--no-build", "--wait", "--wait-timeout", "300"],
                cwd=ROOT,
                env=env,
                check=True,
            )
            exercise_cloud_health(compose, project, env)
            subprocess.run(
                [
                    *compose,
                    "exec",
                    "-T",
                    "--user",
                    "1000:1000",
                    "samsung-health",
                    "samsung-re-health",
                    "status",
                ],
                cwd=ROOT,
                env=env,
                check=True,
            )
        except subprocess.CalledProcessError:
            subprocess.run([*compose, "logs", "--tail", "50"], cwd=ROOT, env=env, check=False)
            raise
        finally:
            validate(render_compose(compose, env), project, fixture)
            subprocess.run(
                [*compose, "down", "--volumes", "--remove-orphans"],
                cwd=ROOT,
                env=env,
                check=True,
            )
            image = subprocess.run(
                ["docker", "image", "ls", "--quiet", f"{project}:local"],
                cwd=ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            if image.stdout.strip():
                subprocess.run(
                    ["docker", "image", "rm", f"{project}:local"], cwd=ROOT, env=env, check=True
                )


INIT_FIXTURE = r"""
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from samsung_health_cloud.schedule_store import ScheduleStore

for name in sys.argv[1:]:
    os.chown(name, 1000, 1000)
    os.chmod(name, 0o700)
os.setgid(1000)
os.setuid(1000)
store = ScheduleStore(Path('/run/samsung-health-sync/schedule.sqlite3'))
now = datetime.now(UTC)
# Keep the worker idle during the synthetic sync attempts.
run = store.admit(now, slot=now + timedelta(hours=1))
assert run is not None
store.claim(now)
store.finish(run.id, 'success', now)
"""


SET_SYNC_RESULT = r"""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from samsung_health_cloud.schedule_store import ScheduleStore

store = ScheduleStore(Path('/run/samsung-health-sync/schedule.sqlite3'))
outcome = sys.argv[1]
now = datetime.now(UTC) - timedelta(minutes=int(sys.argv[2]))
run_id = uuid4().hex
with store._connect() as db:
    stamp = now.isoformat(timespec='microseconds')
    db.execute("INSERT INTO runs(job,id,state,requested_at,started_at) VALUES ('sync',?,'running',?,?)",
               (run_id, stamp, stamp))
store.finish(run_id, outcome, now, 'cloud_unreachable' if outcome == 'error' else None)
"""


EXERCISE = r"""
import sys
from contextlib import closing
from pathlib import Path
import httpx
from samsung_health_cloud.cache import HealthCache

cache = HealthCache(Path('/data/.local/share/samsung-health-cloud/health.sqlite3'))
manifest = 'com.samsung.health.heart_rate'
with closing(cache._connect()) as db, db:
    db.execute('INSERT OR REPLACE INTO manifests VALUES (?, 1, 1, "")', (manifest,))
cache.upsert_documents(manifest, [{'data': {'datauuid': 'synthetic-qa', 'start_time': 1700000000000, 'heart_rate': 73}}])
expected = sys.argv[1]
transport = httpx.HTTPTransport(uds='/run/shmcp/mcp/mcp.sock')
with httpx.Client(transport=transport, trust_env=False, timeout=60) as local:
    health = local.get('http://localhost/healthz')
    assert health.status_code == (503 if expected == 'unhealthy' else 200), health.text
    assert health.json()['status'] == expected, health.text
with httpx.Client(base_url='http://127.0.0.1', headers={'Host': 'samsung-health', 'Accept': 'application/json, text/event-stream'}, trust_env=False, timeout=60) as client:
    assert client.get('/healthz').status_code == 404
    def request(method, params):
        response = client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        response.raise_for_status()
        return response.json()['result']
    assert request('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'qa', 'version': '1'}})['serverInfo']['name'] == 'samsung-re-health'
    tools = {tool['name'] for tool in request('tools/list', {})['tools']}
    assert {'status', 'read_records', 'sync_status'} <= tools
    result = request('tools/call', {'name': 'sync_status', 'arguments': {}})
    connection = result['structuredContent']['connection']
    assert not result['isError'] and connection['persistent_failure'] == (expected == 'unhealthy'), connection
    result = request('tools/call', {'name': 'read_records', 'arguments': {'manifest_id': 'heart_rate', 'limit': 1}})
    assert not result['isError'], result
    records = result['structuredContent']['records']
    assert len(records) == 1 and records[0]['heart_rate'] == 73, result
print('Synthetic persisted heart rate read through HTTP MCP backend')
"""


if __name__ == "__main__":
    main()

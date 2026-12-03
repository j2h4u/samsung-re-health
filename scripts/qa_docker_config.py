"""Validate Docker configuration without loading the project environment file."""

import os
import shutil
import subprocess


def main() -> None:
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG")
        if key in os.environ
    }
    docker = shutil.which("docker", path=env.get("PATH"))
    if docker is None:
        raise RuntimeError("Docker is required for the container checks")
    subprocess.run(
        [docker, "compose", "--env-file", "/dev/null", "config", "--no-env-resolution", "--quiet"],
        env=env,
        check=True,
    )
    subprocess.run([docker, "build", "--check", "."], env=env, check=True)


if __name__ == "__main__":
    main()

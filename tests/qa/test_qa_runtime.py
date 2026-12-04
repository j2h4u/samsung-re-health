"""The runtime smoke must never operate on production resources."""

from copy import deepcopy
from pathlib import Path

import pytest
from scripts.qa_runtime import COMMAND, ROOT, TARGETS, validate


def test_isolation_validation(tmp_path: Path) -> None:
    project = "samsung-health-qa-test"
    service = {
        "container_name": project,
        "image": f"{project}:local",
        "command": COMMAND,
        "build": {"context": str(ROOT), "dockerfile": "Dockerfile"},
        "networks": {"isolated": {}},
        "volumes": [
            {"type": "volume", "source": name, "target": target}
            for name, target in TARGETS.items()
            if name != "auth"
        ]
        + [
            {
                "type": "bind",
                "source": str(tmp_path / "auth"),
                "target": TARGETS["auth"],
                "read_only": True,
            }
        ],
    }
    config = {
        "name": project,
        "services": {"samsung-health": service},
        "networks": {"isolated": {"name": project, "internal": True}},
        "volumes": {name: {"name": f"{project}-{name}"} for name in TARGETS if name != "auth"},
    }
    validate(config, project, tmp_path)
    for mutation in (
        "mount",
        "network",
        "login",
        "port",
        "container",
        "env_file",
        "privileged",
        "profile",
        "build",
        "driver",
    ):
        unsafe = deepcopy(config)
        if mutation == "mount":
            unsafe["services"]["samsung-health"]["volumes"][0]["source"] = "/srv/production"
        elif mutation == "network":
            unsafe["networks"]["isolated"]["internal"] = False
        elif mutation == "login":
            unsafe["services"]["samsung-login"] = {}
        elif mutation == "port":
            unsafe["services"]["samsung-health"]["ports"] = ["6080:6080"]
        elif mutation == "build":
            unsafe["services"]["samsung-health"]["build"]["context"] = "/srv"
        elif mutation == "driver":
            unsafe["networks"]["isolated"]["driver"] = "host"
        elif mutation in {"env_file", "privileged", "profile"}:
            unsafe["services"]["samsung-health"][
                "profiles" if mutation == "profile" else mutation
            ] = ["unsafe"]
        else:
            unsafe["services"]["samsung-health"]["container_name"] = "mcp-samsung-health"
        with pytest.raises(ValueError):
            validate(unsafe, project, tmp_path)

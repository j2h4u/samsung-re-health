"""Audit the locked dependency set."""

import subprocess
import tempfile
from pathlib import Path


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        requirements = Path(directory) / "requirements.txt"
        with requirements.open("w") as output:
            subprocess.run(
                [
                    "uv",
                    "export",
                    "--locked",
                    "--all-groups",
                    "--all-extras",
                    "--no-emit-project",
                    "--no-emit-workspace",
                    "--no-emit-local",
                    "--no-header",
                    "--no-annotate",
                    "--no-editable",
                ],
                stdout=output,
                check=True,
            )
        subprocess.run(
            ["pip-audit", "-r", str(requirements), "--strict", "--no-deps", "--disable-pip"],
            check=True,
        )


if __name__ == "__main__":
    main()

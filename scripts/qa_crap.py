"""Enforce complexity and coverage-based CRAP limits."""

import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    with tempfile.TemporaryDirectory() as directory:
        coverage = str(Path(directory) / "coverage.json")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "no:tach",
                "-m",
                "not integration and not slow",
                "--cov=src/samsung_health_cloud",
                "--cov=deploy",
                f"--cov-report=json:{coverage}",
            ],
            check=True,
        )
        statuses: list[int] = []
        for source in ("src/samsung_health_cloud", "deploy"):
            print(f"Checking complexity and CRAP for {source}", flush=True)
            check = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.crap_gate",
                    "--coverage",
                    coverage,
                    "--src",
                    source,
                    "--threshold",
                    "30",
                    "--max-complexity",
                    "10",
                ],
                check=False,
            )
            statuses.append(check.returncode)
        return int(any(statuses))


if __name__ == "__main__":
    raise SystemExit(main())

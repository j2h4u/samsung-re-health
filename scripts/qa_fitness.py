"""Write the optional smellcheck report."""

import subprocess
from pathlib import Path


def main() -> None:
    with Path("reports/fitness-smellcheck.tmp.json").open("w") as output:
        subprocess.run(
            [
                "smellcheck",
                "src",
                "deploy",
                "--ignore",
                "SC602,SC701",
                "--min-severity",
                "info",
                "--no-cache",
                "--fail-on",
                "error",
                "--format",
                "json",
            ],
            stdout=output,
            check=True,
        )


if __name__ == "__main__":
    main()

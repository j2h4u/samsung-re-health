"""Build distributables in isolation and check privacy and installed entry points."""

import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.verify_privacy import scan_archives, scan_tree


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(["uv", "build", "--out-dir", directory], check=True)
        violations = scan_tree(Path.cwd()) + scan_archives(Path(directory))
        if violations:
            raise SystemExit("\n".join(violations))
        subprocess.run([sys.executable, "-m", "scripts.smoke_wheel_mcp", directory], check=True)


if __name__ == "__main__":
    main()

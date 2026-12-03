#!/usr/bin/env python3
from __future__ import annotations

import os
import re
import subprocess
import sys
import tarfile
import zipfile
import zlib
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

# Construct forbidden patterns dynamically to avoid self-matching
_MAINTAINER_NAME = "".join(["her", "mes"])  # noqa: FLY002 - Split patterns prevent this scanner from matching itself.
_MAINTAINER_HOME = "".join(["/ho", "me/", _MAINTAINER_NAME])  # noqa: FLY002 - Split patterns prevent this scanner from matching itself.
_PERSONAL_EMAIL = "".join(["char", "les@"])  # noqa: FLY002 - Split patterns prevent this scanner from matching itself.
_FORBIDDEN_MODELS = ["".join(["SM-S", "928B"]), "".join(["SM-S", "938B"])]  # noqa: FLY002 - Split patterns prevent this scanner from matching itself.

FORBIDDEN_REGEXES = [
    re.compile(re.escape(_MAINTAINER_HOME)),
    re.compile(re.escape(_PERSONAL_EMAIL), re.IGNORECASE),
] + [re.compile(re.escape(m)) for m in _FORBIDDEN_MODELS]

FORBIDDEN_EXTENSIONS = {
    ".apk",
    ".jadx",
    ".dex",
    ".sqlite3",
    ".db",
    ".pcap",
}

SCANNED_EXTENSIONS = {
    ".py",
    ".md",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".txt",
    ".sh",
}

IGNORED_DIRS = {
    ".git",
    ".venv",
    ".agy",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
}


def scan_tree(root_dir: Path) -> list[str]:
    violations = []
    for root, dirs, files in os.walk(root_dir):
        # Skip ignored directories in place
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]

        for fname in files:
            fpath = Path(root) / fname
            rel_path = fpath.relative_to(root_dir)

            # Check forbidden file extensions
            if fpath.suffix.lower() in FORBIDDEN_EXTENSIONS:
                violations.append(f"Forbidden file extension: {rel_path}")
                continue

            # Check content of text files
            if fpath.suffix.lower() in SCANNED_EXTENSIONS:
                try:
                    content = fpath.read_text(encoding="utf-8", errors="ignore")
                except (OSError, UnicodeError) as exc:
                    violations.append(f"Cannot read file {rel_path}: {exc}")
                    continue

                for pat in FORBIDDEN_REGEXES:
                    if pat.search(content):
                        violations.append(f"Forbidden string pattern found in {rel_path}")
                        break

    return violations


def scan_git_history(repo_root: Path) -> list[str]:
    violations = []
    try:
        res = subprocess.run(
            ["git", "log", "-p", "-n", "50", "--", "."],  # noqa: S607 - Fixed git command reads the selected repository.
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            # Check commit messages and diff additions
            added_lines = [
                line[1:]
                for line in res.stdout.splitlines()
                if line.startswith("+") and not line.startswith("+++")
            ]
            for line in added_lines:
                for pat in FORBIDDEN_REGEXES:
                    if pat.search(line):
                        violations.append(
                            "Forbidden string pattern found in recent git history diff"
                        )
                        return violations
    except (OSError, UnicodeError, subprocess.SubprocessError, ValueError) as exc:
        violations.append(f"Failed to scan git history: {exc}")
    return violations


def _scan_member(
    kind: str, archive: Path, name: str, read: Callable[[], bytes], violations: list[str]
) -> None:
    if any(name.endswith(ext) for ext in FORBIDDEN_EXTENSIONS):
        violations.append(f"{kind} {archive.name} contains forbidden file: {name}")
    if ".agy" in name or ".git/" in name or name.endswith("/.git") or name == ".git":
        violations.append(f"{kind} {archive.name} contains internal directory: {name}")
    if any(name.endswith(ext) for ext in SCANNED_EXTENSIONS):
        content = read().decode("utf-8", errors="ignore")
        if any(pat.search(content) for pat in FORBIDDEN_REGEXES):
            violations.append(
                f"{kind} {archive.name} file {name} contains forbidden string pattern"
            )


def _scan_sdist(sdist: Path, violations: list[str]) -> None:
    with tarfile.open(sdist, "r:gz") as tf:
        members = tf.getmembers()
        if not any(".skills" in member.name for member in members):
            violations.append(f"sdist {sdist.name} must include .skills/ documentation")
        for member in members:

            def read(member: tarfile.TarInfo = member) -> bytes:
                stream = tf.extractfile(member) if member.isfile() else None
                if stream is None:
                    return b""
                with closing(stream):
                    return stream.read()

            _scan_member("sdist", sdist, member.name, read, violations)


def _scan_wheel(wheel: Path, violations: list[str]) -> None:
    with zipfile.ZipFile(wheel, "r") as zf:
        names = zf.namelist()
        if any(".skills" in name for name in names):
            violations.append(f"wheel {wheel.name} must NOT include .skills/ directory")
        for name in names:
            _scan_member("wheel", wheel, name, lambda name=name: zf.read(name), violations)


def scan_archives(dist_dir: Path) -> list[str]:
    violations = []
    for pattern, kind, scan in (
        ("*.tar.gz", "sdist", _scan_sdist),
        ("*.whl", "wheel", _scan_wheel),
    ):
        for archive in dist_dir.glob(pattern):
            try:
                scan(archive, violations)
            except (
                OSError,
                EOFError,
                ValueError,
                RuntimeError,
                NotImplementedError,
                tarfile.TarError,
                zipfile.BadZipFile,
                zlib.error,
            ) as exc:
                violations.append(f"Failed to inspect {kind} {archive}: {exc}")
    return violations


def main() -> int:
    repo_root = Path(__file__).parent.parent
    violations = scan_tree(repo_root)

    dist_path = repo_root / "dist"
    if dist_path.exists():
        archive_violations = scan_archives(dist_path)
        violations.extend(archive_violations)

    if violations:
        print(f"FAILED: Found {len(violations)} privacy/archive violation(s):", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1

    print("SUCCESS: Tree and archive privacy scan completely clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

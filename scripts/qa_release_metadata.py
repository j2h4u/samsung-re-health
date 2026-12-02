"""Check prospective pull request release metadata."""

import os
import subprocess
import sys


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def main() -> None:
    base = git("merge-base", "origin/main", "HEAD")
    commits = git("rev-list", "--no-merges", f"{base}..HEAD").splitlines()
    if not commits:
        raise SystemExit("No commits to validate against origin/main")
    title = os.environ.get("TITLE") or git("log", "-1", "--format=%s", commits[-1])
    subprocess.run(
        [sys.executable, "-m", "scripts.validate_pr_title", "--title", title], check=True
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.validate_pr_commits",
            "--base-sha",
            base,
            "--head-sha",
            git("rev-parse", "HEAD"),
        ],
        check=True,
    )
    body = os.environ.get("BODY")
    if body:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.validate_release_notes",
                "--body-file",
                body,
                "--commit-count",
                str(len(commits)),
            ],
            check=True,
        )
    elif len(commits) > 1:
        raise SystemExit(
            "Multiple commits require a PR body with BEGIN_COMMIT_OVERRIDE; pass the body file."
        )


if __name__ == "__main__":
    main()

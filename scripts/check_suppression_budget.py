# Adapted from python-docker-service-template, Copyright (c) 2026 Max Brashenko.
# Licensed under PolyForm Noncommercial 1.0.0; see scripts/TEMPLATE-QA-LICENSE.
from __future__ import annotations

import hashlib
import io
import json
import re
import tokenize
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import cast

CONFIG_TABLE = ("tool", "samsung_re_health", "suppressions")
DEFAULT_SCAN_PATHS = ("src", "scripts", "tests", "pyproject.toml", "Justfile", ".github/workflows")
SUPPRESSION_PATTERNS = {
    "noqa": re.compile(r"#\s*noqa(?::|\b)", re.IGNORECASE),
    "type_ignore": re.compile(r"#\s*type:\s*ignore(?:\[|\b)"),
    "pyright": re.compile(r"#\s*pyright:\s*ignore(?:\[|\b)"),
    "pylint": re.compile(r"#\s*pylint:\s*disable="),
    "ruff": re.compile(r"#\s*ruff:\s*noqa(?::|\b)", re.IGNORECASE),
}
TEXT_SUFFIXES = {".py", ".toml", ".yml", ".yaml"}
INLINE_NOQA = re.compile(
    r"^(?!#).+?\s+#\s*noqa:\s*[A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*(?:\s+(?:#|-).*)?\s*$"
)


@dataclass(frozen=True, slots=True)
class Finding:
    category: str
    path: Path
    line_number: int
    line: str
    context: tuple[str, str] = ("", "")
    statement: str = ""


def _expect_table(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(context)
    return cast(dict[str, object], value)


def _config(root: Path) -> dict[str, object]:
    pyproject = _expect_table(
        tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")),
        "pyproject must be a table",
    )
    current: object = pyproject
    for key in CONFIG_TABLE:
        if not isinstance(current, dict) or key not in current:
            return {}
        current = current[key]
    return _expect_table(current, "[tool.samsung_re_health.suppressions] must be a table")


def _scan_paths(root: Path, config: dict[str, object]) -> list[Path]:
    raw_paths = config.get("paths", list(DEFAULT_SCAN_PATHS))
    if not isinstance(raw_paths, list):
        raise TypeError("[tool.samsung_re_health.suppressions].paths must be a list")
    return [root / str(path) for path in raw_paths]


def _baseline(config: dict[str, object]) -> dict[str, int]:
    raw_baseline = config.get("baseline", {})
    if not isinstance(raw_baseline, dict):
        raise TypeError("[tool.samsung_re_health.suppressions.baseline] must be a table")
    baseline: dict[str, int] = {}
    for category in SUPPRESSION_PATTERNS:
        value = raw_baseline.get(category, 0)
        if not isinstance(value, int) or value < 0:
            raise TypeError(f"suppression baseline for {category} must be a non-negative integer")
        baseline[category] = value
    return baseline


def _iter_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.exists():
        return []
    return sorted(item for item in path.rglob("*") if item.is_file() and _is_text_candidate(item))


def _is_text_candidate(path: Path) -> bool:
    return path.name == "Justfile" or path.suffix in TEXT_SUFFIXES


def _python_comments(source: str) -> dict[int, tuple[str, int, int]]:
    comments: dict[int, tuple[str, int, int]] = {}
    start = 0
    pending: list[tuple[int, str, int]] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if (
            token.type
            not in (
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENDMARKER,
            )
            and not start
        ):
            start = token.start[0]
        if token.type == tokenize.COMMENT:
            if start:
                pending.append((token.start[0], token.string, start))
            else:
                comments[token.start[0]] = (token.string, token.start[0], token.start[0])
        if token.type == tokenize.NEWLINE:
            for number, comment, first in pending:
                comments[number] = (comment, first, token.end[0])
            pending.clear()
            start = 0
    return comments


def _scan_file(root: Path, path: Path) -> list[Finding]:
    findings: list[Finding] = []
    source = path.read_text(encoding="utf-8")
    lines = source.split("\n")
    comments = _python_comments(source) if path.suffix == ".py" else {}
    for line_number, line in enumerate(lines, start=1):
        if path.suffix == ".py" and line_number not in comments:
            continue
        comment, first, last = comments.get(line_number, (line, line_number, line_number))
        for category, pattern in SUPPRESSION_PATTERNS.items():
            if pattern.search(comment):
                findings.append(
                    Finding(
                        category=category,
                        path=path.relative_to(root),
                        line_number=line_number,
                        line=line.strip(),
                        statement="\n".join(lines[first - 1 : last]),
                        context=(
                            next(
                                (
                                    item.strip()
                                    for item in reversed(lines[: first - 1])
                                    if item.strip()
                                ),
                                "",
                            ),
                            next((item.strip() for item in lines[last:] if item.strip()), ""),
                        ),
                    )
                )
    return findings


def _scan(root: Path, paths: list[Path]) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        for candidate in _iter_files(path):
            findings.extend(_scan_file(root, candidate))
    return findings


def _fingerprint(finding: Finding) -> str:
    return hashlib.sha256(
        json.dumps([finding.context[0], finding.statement, finding.context[1]]).encode()
    ).hexdigest()


def _acceptances(root: Path) -> Counter[tuple[str, str]]:
    path = root / ".suppression-acceptances.json"
    if not path.exists():
        return Counter()
    raw_registry = cast(object, json.loads(path.read_text(encoding="utf-8")))
    registry = _expect_table(raw_registry, "acceptances must be an object")
    accepted: Counter[tuple[str, str]] = Counter()
    for filename, fingerprints in registry.items():
        if not isinstance(filename, str) or not isinstance(fingerprints, list):
            raise TypeError("acceptances must map paths to lists of fingerprints")
        for fingerprint in fingerprints:
            if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                raise ValueError("invalid suppression fingerprint")
            accepted[filename, fingerprint] += 1
    return accepted


def _check_noqa(root: Path, findings: list[Finding]) -> bool:
    accepted = _acceptances(root)
    actual: Counter[tuple[str, str]] = Counter()
    valid = True
    for finding in findings:
        if finding.category != "noqa":
            continue
        if finding.path.suffix != ".py" or not INLINE_NOQA.fullmatch(finding.line):
            print(f"  {finding.path}:{finding.line_number}: invalid noqa: {finding.line}")
            valid = False
        if (str(finding.path), _fingerprint(finding)) not in accepted:
            print(f"  {finding.path}:{finding.line_number}: unreviewed noqa: {finding.line}")
        actual[str(finding.path), _fingerprint(finding)] += 1
    for (path, fingerprint), count in (actual - accepted).items():
        print(f"  unreviewed noqa: {path}: {fingerprint} ({count})")
        valid = False
    for (path, fingerprint), count in (accepted - actual).items():
        print(f"  stale noqa acceptance: {path}: {fingerprint} ({count})")
        valid = False
    return valid


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    config = _config(root)
    baseline = _baseline(config)
    findings = _scan(root, _scan_paths(root, config))
    counts = dict.fromkeys(SUPPRESSION_PATTERNS, 0)
    for finding in findings:
        counts[finding.category] += 1

    offenders = [
        category
        for category, count in counts.items()
        if category != "noqa" and count > baseline[category]
    ]
    noqa_ok = _check_noqa(root, findings)
    if offenders or not noqa_ok:
        print("Suppression budget failed:")
        for category in offenders:
            print(f"  {category}: {counts[category]} found, budget {baseline[category]}")
        for finding in findings:
            if finding.category in offenders:
                print(f"  {finding.path}:{finding.line_number}: {finding.category}: {finding.line}")
        return 1

    summary = ", ".join(
        f"{category}={counts[category]}/{counts[category] if category == 'noqa' else baseline[category]}"
        for category in sorted(counts)
    )
    print(f"Suppression budget passed: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

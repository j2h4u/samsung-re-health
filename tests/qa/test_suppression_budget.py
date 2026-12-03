from __future__ import annotations

import json
from pathlib import Path

from scripts.check_suppression_budget import _check_noqa, _fingerprint, _scan_file


def test_reviewed_noqa_tracks_context_and_rejects_stale(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    source.write_text("before()\nvalue = call()  # noqa: F841\nafter()\n")
    findings = _scan_file(tmp_path, source)
    registry = tmp_path / ".suppression-acceptances.json"
    registry.write_text(json.dumps({"example.py": [_fingerprint(findings[0])]}))
    assert _check_noqa(tmp_path, findings)

    source.write_text("unrelated()\n\nbefore()\nvalue = call()  # noqa: F841\nafter()\n")
    assert _check_noqa(tmp_path, _scan_file(tmp_path, source))
    source.write_text("other()\nvalue = call()  # noqa: F841\nafter()\n")
    assert not _check_noqa(tmp_path, _scan_file(tmp_path, source))
    source.write_text("before()\nvalue = call()\nafter()\n")
    assert not _check_noqa(tmp_path, _scan_file(tmp_path, source))


def test_bare_noqa_cannot_be_accepted(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    for line in (
        "value = call()  # noqa",
        "# noqa: F841",
        "# comment  # noqa: F841",
        "value = call()  # noqa: F",
    ):
        source.write_text(line + "\n")
        findings = _scan_file(tmp_path, source)
        (tmp_path / ".suppression-acceptances.json").write_text(
            json.dumps({"example.py": [_fingerprint(findings[0])]})
        )
        assert not _check_noqa(tmp_path, findings)


def test_noqa_reason_styles(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    for suffix in (" - reason", "  # reason"):
        source.write_text(f"value = call()  # noqa: F841{suffix}\n")
        findings = _scan_file(tmp_path, source)
        (tmp_path / ".suppression-acceptances.json").write_text(
            json.dumps({"example.py": [_fingerprint(findings[0])]})
        )
        assert _check_noqa(tmp_path, findings)


def test_duplicate_and_moved_acceptances_are_rejected(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    source.write_text("value = call()  # noqa: F841\n")
    findings = _scan_file(tmp_path, source)
    fingerprint = _fingerprint(findings[0])
    registry = tmp_path / ".suppression-acceptances.json"
    registry.write_text(json.dumps({"example.py": [fingerprint, fingerprint]}))
    assert not _check_noqa(tmp_path, findings)
    registry.write_text(json.dumps({"other.py": [fingerprint]}))
    assert not _check_noqa(tmp_path, findings)
    registry.unlink()
    assert not _check_noqa(tmp_path, findings)


def test_strings_are_not_comments_and_multiline_statement_is_bound(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    source.write_text('text = "# noqa: F841"\n')
    assert not _scan_file(tmp_path, source)
    statement = 'query = """first\n  second\n"""  # noqa: F841\n'
    source.write_text(statement)
    findings = _scan_file(tmp_path, source)
    (tmp_path / ".suppression-acceptances.json").write_text(
        json.dumps({"example.py": [_fingerprint(findings[0])]})
    )
    assert _check_noqa(tmp_path, findings)
    for old, replacement in (("first", "first changed"), ("  second", "    second")):
        source.write_text(statement.replace(old, replacement))
        assert not _check_noqa(tmp_path, _scan_file(tmp_path, source))

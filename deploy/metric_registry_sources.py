#!/usr/bin/env python3
"""Discover Samsung Health manifest names from local metadata sources."""

from __future__ import annotations

import argparse
import json
import re
import selectors
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from xml.parsers import expat

_NAME = re.compile(r"com\.samsung\.(?:health|shealth)(?:\.[a-z0-9_]+)+\Z")
_ARCHIVE_NAME = re.compile(r"(com\.samsung\.(?:health|shealth)(?:\.[a-z0-9_]+)+)\.\d{8,20}\.csv\Z")
_ARCHIVE_FILE = re.compile(r"samsunghealth_.*\.(?:zip|7z)\Z", re.IGNORECASE)
_MAX_NAMES = 1000
_MAX_APKS = 1000
_MAX_ARCHIVE_MEMBERS = 250_000
_MAX_APK_MEMBERS = 50_000
_MAX_XML_BYTES = 16 * 1024 * 1024
_MAX_TEXT_BYTES = 1024 * 1024
_MAX_LISTING_BYTES = 64 * 1024 * 1024
_MAX_LISTING_SECONDS = 60


class SourceError(Exception):
    def __init__(self, source: str):
        self.source = source
        label = {
            "archive": "archive source",
            "source": "source directory",
            "cache": "cache source",
        }.get(source, source)
        super().__init__(f"invalid {label}")


def _add_name(names: set[str], value: object) -> None:
    if _valid_name(value):
        names.add(value)
        if len(names) > _MAX_NAMES:
            raise SourceError("discovery")


def _valid_name(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 255 and _NAME.fullmatch(value) is not None


def _read_cache(path: Path, names: set[str]) -> None:
    if not path.exists():
        return
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            for (name,) in db.execute("SELECT manifest_id FROM manifests"):
                _add_name(names, name)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise SourceError("cache") from exc


def _seven_zip_names(archive: Path):
    executable = shutil.which("7zz") or shutil.which("7za")
    if not executable:
        raise SourceError("archive")
    process = subprocess.Popen(
        [executable, "l", "-slt", "-ba", "-p-", "--", str(archive)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + _MAX_LISTING_SECONDS
    total = 0
    pending = b""
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                timeout = deadline - time.monotonic()
                if timeout <= 0 or not selector.select(timeout):
                    raise SourceError("archive")
                chunk = process.stdout.read1(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_LISTING_BYTES:
                    raise SourceError("archive")
                pending += chunk
                lines = pending.split(b"\n")
                pending = lines.pop()
                if len(pending) > _MAX_TEXT_BYTES:
                    raise SourceError("archive")
                for line in lines:
                    if line.startswith(b"Path = "):
                        yield line[7:].decode("utf-8")
            if pending or process.wait(timeout=max(0, deadline - time.monotonic())):
                raise SourceError("archive")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()


def _archive_members(archive: Path) -> Iterator[str]:
    if archive.suffix.lower() == ".7z":
        yield from _seven_zip_names(archive)
    else:
        with zipfile.ZipFile(archive) as zipped:
            yield from (member.filename for member in zipped.infolist())


def _read_archives(directory: Path | None, names: set[str], *, archive: Path | None = None) -> None:
    try:
        if archive is not None:
            if not archive.is_file() or archive.suffix.lower() not in {".zip", ".7z"}:
                raise SourceError("archive")
            archives = [archive]
        elif directory is not None and directory.exists():
            if not directory.is_dir():
                raise SourceError("archive")
            archives = [p for p in directory.iterdir() if _ARCHIVE_FILE.fullmatch(p.name)]
            if len(archives) > _MAX_APKS:
                raise SourceError("archive")
        else:
            return
        for path in archives:
            with closing(_archive_members(path)) as members:
                for count, filename in enumerate(members, 1):
                    if count > _MAX_ARCHIVE_MEMBERS:
                        raise SourceError("archive")
                    match = _ARCHIVE_NAME.fullmatch(Path(filename).name)
                    if match:
                        _add_name(names, match.group(1))
    except (
        OSError,
        UnicodeError,
        zipfile.BadZipFile,
        RuntimeError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise SourceError("archive") from exc


def _xml_root_id(data: bytes) -> str | None:
    parser = expat.ParserCreate()
    root_id: str | None = None
    depth = 0

    def start(_tag: str, attrs: dict[str, str]) -> None:
        nonlocal depth, root_id
        depth += 1
        if depth == 1:
            root_id = attrs.get("id")

    def end(_tag: str) -> None:
        nonlocal depth
        depth -= 1

    def forbidden(*_args: object) -> None:
        raise ValueError("DTD or entity declarations are not allowed")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = lambda *_args: 0
    parser.Parse(data, True)
    return root_id


def _read_source_dir(directory: Path, names: set[str], *, suffix: str | None = None) -> None:
    if not directory.exists():
        return
    try:
        if not directory.is_dir():
            raise SourceError("source")
        apks = sorted(directory.glob("*.apk")) if suffix in (None, "apk") else []
        if len(apks) > _MAX_APKS:
            raise SourceError("source")
        for apk in apks:
            with zipfile.ZipFile(apk) as zipped:
                members = zipped.infolist()
                if len(members) > _MAX_APK_MEMBERS:
                    raise SourceError("source")
                xml_size = 0
                for member in members:
                    if not (
                        member.filename.startswith("assets/datamanifest/")
                        and member.filename.endswith(".xml")
                    ):
                        continue
                    if member.file_size > _MAX_XML_BYTES:
                        raise SourceError("source")
                    xml_size += member.file_size
                    if xml_size > _MAX_XML_BYTES:
                        raise SourceError("source")
                    with zipped.open(member) as stream:
                        data = stream.read(_MAX_XML_BYTES + 1)
                    if len(data) > _MAX_XML_BYTES:
                        raise SourceError("source")
                    root_id = _xml_root_id(data)
                    if not _valid_name(root_id):
                        raise SourceError("source")
                    _add_name(names, root_id)
        for path in sorted(directory.glob("*.txt")) if suffix in (None, "txt") else []:
            if path.stat().st_size > _MAX_TEXT_BYTES:
                raise SourceError("source")
            with path.open("rb") as stream:
                data = stream.read(_MAX_TEXT_BYTES + 1)
            if len(data) > _MAX_TEXT_BYTES:
                raise SourceError("source")
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                if not _valid_name(line):
                    raise SourceError("source")
                _add_name(names, line)
    except SourceError:
        raise
    except (
        OSError,
        UnicodeError,
        zipfile.BadZipFile,
        RuntimeError,
        ValueError,
        expat.ExpatError,
    ) as exc:
        raise SourceError("source") from exc


def discover(
    cache: Path, archive_dir: Path | None, source_dir: Path, *, archive: Path | None = None
) -> list[str]:
    names: set[str] = set()
    _read_cache(cache, names)
    _read_archives(archive_dir, names, archive=archive)
    _read_source_dir(source_dir, names)
    return sorted(names)


def _read_registry(path: Path) -> set[str]:
    if path.stat().st_size > _MAX_LISTING_BYTES:
        raise SourceError("registry")
    registry = json.loads(path.read_bytes())
    if not isinstance(registry, dict) or not isinstance(registry.get("names"), list):
        raise SourceError("registry")
    saved: set[str] = set()
    for name in registry["names"]:
        if not _valid_name(name):
            raise SourceError("registry")
        _add_name(saved, name)
    return saved


def _source_report(saved: set[str], sources: dict[str, set[str]]) -> dict:
    return {
        "missing_from_registry": {key: sorted(value - saved) for key, value in sources.items()},
        "account_presence": "unverified",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", required=True, type=Path)
    archives = parser.add_mutually_exclusive_group()
    archives.add_argument("--archive", type=Path, help="check one mobile export (.zip or .7z)")
    archives.add_argument("--archive-dir", type=Path, help="check exports in an explicit directory")
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--report-against", type=Path, metavar="REGISTRY")
    args = parser.parse_args(argv)
    try:
        if args.report_against:
            saved = _read_registry(args.report_against)
            sources: dict[str, set[str]] = {
                key: set() for key in ("cache", "archive", "apk", "name_lists")
            }
            _read_cache(args.cache, sources["cache"])
            _read_archives(args.archive_dir, sources["archive"], archive=args.archive)
            _read_source_dir(args.source_dir, sources["apk"], suffix="apk")
            _read_source_dir(args.source_dir, sources["name_lists"], suffix="txt")
            print(json.dumps(_source_report(saved, sources)))
        else:
            print(
                json.dumps(
                    discover(args.cache, args.archive_dir, args.source_dir, archive=args.archive)
                )
            )
    except SourceError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, UnicodeError, ValueError):
        print("invalid registry", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

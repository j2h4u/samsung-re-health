"""Prepare a catalogue candidate without touching account state or publishing it."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import zipfile
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

import httpx

from .exceptions import SamsungHealthCloudError
from .manifest_resolver import DEFAULT_DEVICE_HEADERS, ManifestResolver, Resolution
from .models import ManifestInfo


def _active_catalog(path: Path) -> list[ManifestInfo]:
    try:
        data = json.loads(path.read_bytes())
        raw = [ManifestInfo(**item) for item in data["manifests"]]
        if not raw or len({item.manifest_id for item in raw}) != len(raw):
            raise ValueError
        return raw
    except (OSError, ValueError, KeyError, TypeError):
        raise SamsungHealthCloudError("cannot read a valid, nonempty active catalogue") from None


def _apk_names(path: Path) -> set[str]:
    try:
        names: set[str] = set()
        with zipfile.ZipFile(path) as archive:
            files = [
                info
                for info in archive.infolist()
                if info.filename.startswith("assets/datamanifest/")
                and info.filename.endswith(".xml")
            ]
            if (
                not files
                or len(files) > 1000
                or sum(info.file_size for info in files) > 16 * 1024 * 1024
            ):
                raise ValueError
            for info in files:
                if info.file_size > 1024 * 1024:
                    raise ValueError
                xml = archive.read(info).decode("utf-8")
                if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
                    raise ValueError
                root = ElementTree.fromstring(xml)
                if root.tag.rsplit("}", 1)[-1] != "manifest":
                    raise ValueError
                name = root.attrib["id"]
                ManifestInfo(name, 0, 0)
                names.add(name)
        return names
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, ElementTree.ParseError):
        raise SamsungHealthCloudError("cannot read valid manifest XML resources from APK") from None


def _compare(
    raw: list[ManifestInfo], resolved: Resolution
) -> tuple[list[dict], list[ManifestInfo]]:
    raw_by_name = {item.manifest_id: item for item in raw}
    report = []
    candidate = []
    for entry in resolved.entries:
        old = raw_by_name[entry.name]
        manifest = entry.manifest
        report.append(
            {
                "name": entry.name,
                "status": entry.status,
                "on_disk_revision": old.schema_revision,
                "resolved_revision": manifest.schema_revision if manifest else None,
                "on_disk_version": old.manifest_version,
                "resolved_version": manifest.manifest_version if manifest else None,
                "parent": manifest.parent if manifest else None,
            }
        )
        if manifest:
            candidate.append(
                ManifestInfo(
                    entry.name, manifest.schema_revision, manifest.manifest_version, old.push_id
                )
            )
    return report, candidate


def _write_new(path: Path, candidate: list[ManifestInfo]) -> None:
    temporary = None
    try:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(
                {"manifests": [asdict(item) for item in candidate]},
                output,
                indent=2,
                sort_keys=True,
            )
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, path)
    except OSError:
        raise SamsungHealthCloudError(
            "cannot create candidate; choose a new writable output path"
        ) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--active", type=Path, required=True, help="existing active catalogue, read only"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="new candidate file; never overwritten"
    )
    parser.add_argument("--apk", type=Path, help="optional local APK containing XML resources")
    args = parser.parse_args(argv)
    report = {"checked_at": datetime.now(UTC).isoformat(), "active": [], "extra": [], "errors": []}
    try:
        if args.active.resolve() == args.output.resolve() or args.output.exists():
            raise SamsungHealthCloudError(
                "output must be a new file distinct from the active catalogue"
            )
        authorization = os.environ.get("SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION")
        if not authorization:
            raise SamsungHealthCloudError(
                "set SAMSUNG_HEALTH_MANIFEST_AUTHORIZATION in the environment"
            )
        raw = _active_catalog(args.active)
        with httpx.Client(trust_env=False) as client:
            resolver = ManifestResolver(
                client, authorization=authorization, device_headers=DEFAULT_DEVICE_HEADERS
            )
            active = resolver.resolve([item.manifest_id for item in raw])
            report["active"], candidate = _compare(raw, active)
            if args.apk:
                try:
                    extra_names = _apk_names(args.apk) - {item.manifest_id for item in raw}
                except SamsungHealthCloudError:
                    report["errors"].append("cannot read optional APK manifest resources")
                    extra_names = set()
                if extra_names:
                    try:
                        extra = resolver.resolve(extra_names)
                        report["extra"] = [
                            {
                                "name": entry.name,
                                "status": entry.status,
                                "manifest": asdict(entry.manifest) if entry.manifest else None,
                            }
                            for entry in extra.entries
                        ]
                    except (SamsungHealthCloudError, ValueError):
                        report["extra"] = [
                            {"name": name, "status": "error", "manifest": None}
                            for name in sorted(extra_names)
                        ]
                        report["errors"].append("cannot resolve optional APK names")
        if len(candidate) != len(raw):
            raise SamsungHealthCloudError(
                "active catalogue has missing or conflicting metadata; no candidate written"
            )
        _write_new(args.output, candidate)
        report["candidate_written"] = True
    except SamsungHealthCloudError as error:
        report["errors"].append(str(error))
        report["candidate_written"] = False
    except ValueError:
        report["errors"].append("invalid input or metadata authorization")
        report["candidate_written"] = False
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["candidate_written"] else 1


if __name__ == "__main__":
    sys.exit(main())

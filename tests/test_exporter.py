import json
import pathlib
from collections.abc import Iterator
from itertools import product

import pytest

from samsung_health_cloud.auth import SamsungHealthCloudError
from samsung_health_cloud.catalog import ManifestInfo
from samsung_health_cloud.exporter import JsonlExporter


class InterruptingDataClient:
    def __init__(self):
        self.start_tokens = []

    def iter_pages(self, **kwargs: object) -> Iterator[dict[str, object]]:
        self.start_tokens.append(kwargs["start_page_token"])
        yield {
            "documents": [{"data": {"count": 1}}],
            "hasNext": True,
            "nextPageToken": "p2",
        }
        raise RuntimeError("simulated interruption")


class ResumingDataClient:
    def __init__(self):
        self.start_tokens = []

    def iter_pages(self, **kwargs: object) -> Iterator[dict[str, object]]:
        self.start_tokens.append(kwargs["start_page_token"])
        yield {
            "documents": [{"data": {"count": 2}}],
            "hasNext": False,
            "nextPageToken": "",
        }


def test_jsonl_export_resumes_after_a_page_without_duplicates(tmp_path: pathlib.Path):
    manifest = ManifestInfo("com.samsung.health.step_count", 5, 6)
    output = tmp_path / "steps.jsonl"
    first = InterruptingDataClient()
    exporter = JsonlExporter()

    with pytest.raises(RuntimeError, match="interruption"):
        exporter.export_manifest(
            data_client=first,
            manifest=manifest,
            cloud_authorization="Bearer secret",
            output_path=output,
            page_size=200,
        )

    assert first.start_tokens == [None]
    assert not output.exists()
    assert (tmp_path / "steps.jsonl.pages" / "00000000.jsonl").exists()

    second = ResumingDataClient()
    result = exporter.export_manifest(
        data_client=second,
        manifest=manifest,
        cloud_authorization="Bearer secret",
        output_path=output,
        page_size=200,
    )

    assert second.start_tokens == ["p2"]
    assert result.record_count == 2
    records = [json.loads(line) for line in output.read_text().splitlines()]
    assert records == [{"data": {"count": 1}}, {"data": {"count": 2}}]
    state_text = (tmp_path / "steps.jsonl.pages" / "state.json").read_text()
    assert "Bearer secret" not in state_text

    output.unlink()

    class NetworkMustNotBeCalled:
        def iter_pages(self, **_kwargs: object) -> Iterator[dict[str, object]]:
            raise AssertionError("network must not be called for local reassembly")

    rebuilt = exporter.export_manifest(
        data_client=NetworkMustNotBeCalled(),
        manifest=manifest,
        cloud_authorization="Bearer another-secret",
        output_path=output,
        page_size=200,
    )
    assert rebuilt.record_count == 2
    assert output.exists()
    expected_records = [json.loads(line) for line in output.read_text().splitlines()]
    assert expected_records == [{"data": {"count": 1}}, {"data": {"count": 2}}]

    with pytest.raises(SamsungHealthCloudError, match="checkpoint"):
        exporter.export_manifest(
            data_client=NetworkMustNotBeCalled(),
            manifest=manifest,
            cloud_authorization="Bearer another-secret",
            output_path=output,
            page_size=100,
        )

    output.write_text("truncated\n")
    exporter.export_manifest(
        data_client=NetworkMustNotBeCalled(),
        manifest=manifest,
        cloud_authorization="Bearer another-secret",
        output_path=output,
        page_size=200,
    )
    assert [json.loads(line) for line in output.read_text().splitlines()] == expected_records

    extra_page = tmp_path / "steps.jsonl.pages" / "99999999.jsonl"
    extra_page.write_text("{}\n")
    with pytest.raises(SamsungHealthCloudError, match="unexpected export page"):
        exporter.export_manifest(
            data_client=NetworkMustNotBeCalled(),
            manifest=manifest,
            cloud_authorization="Bearer another-secret",
            output_path=output,
            page_size=200,
        )


@pytest.mark.parametrize("crash_at", range(1, 10))
def test_every_durable_export_transition_can_resume(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, crash_at: int
):
    """Enumerate every installed state, page, and output in a two-page run."""
    manifest = ManifestInfo("com.samsung.health.step_count", 1, 1)
    output = tmp_path / "out.jsonl"
    exporter = JsonlExporter()

    class Pages:
        def iter_pages(self, **kwargs: object) -> Iterator[dict[str, object]]:
            start = kwargs["start_page_token"]
            if start is None:
                yield {"documents": [{"n": 1}], "hasNext": True, "nextPageToken": "two"}
            yield {"documents": [{"n": 2}], "hasNext": False}

    original_write = exporter._atomic_write
    original_assemble = exporter._assemble
    installed = 0

    def stop_after_write(path: pathlib.Path, content: bytes) -> None:
        nonlocal installed
        result = original_write(path, content)
        installed += 1
        if installed == crash_at:
            raise RuntimeError("crash")
        return result

    def stop_after_assemble(
        page_dir: pathlib.Path,
        output_path: pathlib.Path,
        page_count: int,
        page_hashes: list[str],
    ) -> str:
        nonlocal installed
        result = original_assemble(page_dir, output_path, page_count, page_hashes)
        installed += 1
        if installed == crash_at:
            raise RuntimeError("crash")
        return result

    monkeypatch.setattr(exporter, "_atomic_write", stop_after_write)
    monkeypatch.setattr(exporter, "_assemble", stop_after_assemble)
    # JSON checkpoints use the class-level writer; intercept that boundary too.
    monkeypatch.setattr(JsonlExporter, "_atomic_write", staticmethod(stop_after_write))
    args = {
        "data_client": Pages(),
        "manifest": manifest,
        "cloud_authorization": "secret",
        "output_path": output,
    }
    with pytest.raises(RuntimeError, match="crash"):
        exporter.export_manifest(**args)
    monkeypatch.setattr(JsonlExporter, "_atomic_write", staticmethod(original_write))
    monkeypatch.setattr(exporter, "_atomic_write", original_write)
    monkeypatch.setattr(exporter, "_assemble", original_assemble)
    result = exporter.export_manifest(**args)
    assert (result.page_count, result.record_count) == (2, 2)
    assert [json.loads(line) for line in output.read_text().splitlines()] == [{"n": 1}, {"n": 2}]


def test_invalid_continuation_does_not_write_page(tmp_path: pathlib.Path):
    class BadPage:
        def iter_pages(self, **_kwargs: object) -> Iterator[dict[str, object]]:
            yield {"documents": [{"n": 1}], "hasNext": True}

    output = tmp_path / "out.jsonl"
    with pytest.raises(SamsungHealthCloudError, match="next page token"):
        JsonlExporter().export_manifest(
            data_client=BadPage(),
            manifest=ManifestInfo("com.samsung.health.step_count", 1, 1),
            cloud_authorization="secret",
            output_path=output,
        )
    assert not list((tmp_path / "out.jsonl.pages").glob("*.jsonl"))


@pytest.mark.parametrize("foreign_file", [False, True])
def test_pending_page_can_be_refetched_only_if_absent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, foreign_file: bool
):
    manifest = ManifestInfo("com.samsung.health.step_count", 1, 1)
    output = tmp_path / "out.jsonl"
    exporter = JsonlExporter()

    class Page:
        def __init__(self, value: int) -> None:
            self.value = value

        def iter_pages(self, **_kwargs: object) -> Iterator[dict[str, object]]:
            yield {"documents": [{"n": self.value}], "hasNext": False}

    save = exporter._atomic_write

    def fail_before_page(path: pathlib.Path, content: bytes) -> None:
        if path.name == "00000000.jsonl":
            raise RuntimeError("crash")
        return save(path, content)

    monkeypatch.setattr(exporter, "_atomic_write", fail_before_page)
    args = {"manifest": manifest, "cloud_authorization": "secret", "output_path": output}
    with pytest.raises(RuntimeError, match="crash"):
        exporter.export_manifest(data_client=Page(1), **args)
    monkeypatch.setattr(exporter, "_atomic_write", save)
    if foreign_file:
        page = tmp_path / "out.jsonl.pages" / "00000000.jsonl"
        page.write_text('{"n": 2}\n')
        with pytest.raises(SamsungHealthCloudError, match="integrity"):
            exporter.export_manifest(data_client=Page(2), **args)
    else:
        result = exporter.export_manifest(data_client=Page(2), **args)
        assert result.record_count == 1
        assert json.loads(output.read_text()) == {"n": 2}


@pytest.mark.parametrize("crashes", list(product((1, 2, 3), repeat=2)))
def test_repeated_crashes_follow_export_model(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    crashes: tuple[int, int],
):
    """Exhaust all nine pairs of early durable-write interruptions."""
    output = tmp_path / "out.jsonl"
    exporter = JsonlExporter()
    original = JsonlExporter._atomic_write
    manifest = ManifestInfo("com.samsung.health.step_count", 1, 1)

    class Pages:
        def iter_pages(self, **kwargs: object) -> Iterator[dict[str, object]]:
            if kwargs["start_page_token"] is None:
                yield {"documents": [{"n": 1}], "hasNext": True, "nextPageToken": "two"}
            yield {"documents": [{"n": 2}], "hasNext": False}

    args = {
        "data_client": Pages(),
        "manifest": manifest,
        "cloud_authorization": "secret",
        "output_path": output,
    }
    for crash_at in crashes:
        calls = 0

        def interrupted(path: pathlib.Path, content: bytes, crash_at: int = crash_at) -> None:
            nonlocal calls
            result = original(path, content)
            calls += 1
            if calls == crash_at:
                raise RuntimeError("crash")
            return result

        monkeypatch.setattr(JsonlExporter, "_atomic_write", staticmethod(interrupted))
        monkeypatch.setattr(exporter, "_atomic_write", interrupted)
        with pytest.raises(RuntimeError, match="crash"):
            exporter.export_manifest(**args)
        monkeypatch.setattr(JsonlExporter, "_atomic_write", staticmethod(original))
        monkeypatch.setattr(exporter, "_atomic_write", original)
    result = exporter.export_manifest(**args)
    assert (result.page_count, result.record_count) == (2, 2)
    assert [json.loads(line) for line in output.read_text().splitlines()] == [{"n": 1}, {"n": 2}]


def test_bounded_export_transition_spec():
    # State: committed count, pending intent, installed pending page, published.
    initial = (0, False, False, False)
    states = {initial}
    covered = set()
    for _ in range(12):
        expanded = set(states)
        for committed, pending, page, published in states:
            transitions = {}
            if committed < 2 and not page:
                transitions["prepare"] = (committed, True, False, False)
            if pending and not page:
                transitions["install"] = (committed, True, True, False)
            if pending and page:
                transitions["commit"] = (committed + 1, False, False, False)
            if committed == 2 and not published:
                transitions["publish"] = (committed, False, False, True)
            transitions["crash_retry"] = (committed, pending, page, published)
            for event, target in transitions.items():
                covered.add(event)
                assert target[0] <= 2
                assert not target[2] or target[1]
                assert not target[3] or target[0] == 2
                expanded.add(target)
        states = expanded
    assert covered == {"prepare", "install", "commit", "publish", "crash_retry"}
    assert (2, False, False, True) in states
    assert len(states) == 8

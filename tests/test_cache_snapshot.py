import json
import pathlib
import time

from samsung_health_cloud.cache import HealthCache
from samsung_health_cloud.cache_snapshot import Selection
from samsung_health_cloud.metric_forms import SLEEP_COACHING_SESSION


def test_projection_snapshot_selection_and_consistency(tmp_path: pathlib.Path):
    cache = HealthCache(tmp_path / "cache.db")
    manifest = "com.samsung.health.example"
    cache.upsert_documents(
        manifest,
        [
            {
                "data": {
                    "id": "one",
                    "start_time": 10,
                    "end_time": 20,
                    "create_time": 15,
                    "date": "2026-01-02",
                    "menstruation_start_date": "2026-01-02",
                    "additional_internal": {"x": 1},
                    "session_id": "s",
                }
            },
            {"data": {"id": "two", "start_time": 30, "end_time": 40}},
        ],
    )
    cache.upsert_documents(
        SLEEP_COACHING_SESSION,
        [{"data": {"id": "s", "start_date": "2026-01-01", "end_date": "2026-01-03"}}],
    )
    with cache.projection_snapshot(deadline=time.monotonic() + 5, timeout=1) as snapshot:

        def ids(selection: Selection, start: int | str, end: int | str) -> list[str]:
            return [
                item[0]
                for item in snapshot.document_candidates(
                    manifest, since_ms=start, until_ms=end, selection=selection
                )
            ]

        assert ids("overlap", 19, 21) == ["one"]
        assert ids("start", 9, 11) == ["one"]
        assert ids("create", 14, 16) == ["one"]
        assert ids("all", 0, 0) == ["one", "two"]
        assert ids("myotest", 0, 50) == ["one"]
        for selection in ("best_record_date", "cycle_date", "coaching_mission_dates"):
            assert ids(selection, "2026-01-02", "2026-01-02") == ["one"]
        assert (
            next(
                iter(
                    snapshot.document_candidates(
                        SLEEP_COACHING_SESSION,
                        since_ms="2026-01-02",
                        until_ms="2026-01-02",
                        selection="coaching_session_dates",
                    )
                )
            )[0]
            == "s"
        )
        assert json.loads(snapshot.envelope_json(manifest, "one"))["data"]["id"] == "one"
        assert snapshot.session_bounds(SLEEP_COACHING_SESSION, "s") == ("2026-01-01", "2026-01-03")
        assert snapshot.has_document(manifest, "one")
        cache.upsert_documents(manifest, [{"data": {"id": "three", "start_time": 50}}])
        assert not snapshot.has_document(manifest, "three")
    with cache.projection_snapshot(deadline=time.monotonic() + 5, timeout=1) as snapshot:
        assert snapshot.has_document(manifest, "three")

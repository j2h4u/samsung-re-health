from zoneinfo import ZoneInfo

from samsung_health_cloud.sql_projection import ProjectionContext, project_record
from samsung_health_cloud.sql_schema import SqlDataset


def test_coaching_mission_projection_uses_session_bounds_without_database():
    dataset = SqlDataset("mission", "sleep_coaching_missions", (), "utc_date", "document")
    day = 1_704_067_200_000
    record = {"session_id": "private-id", "day_index": 1, "mission_id": "WALK"}

    def project(bounds: tuple[int, int] | None):
        return list(
            project_record(
                dataset,
                record,
                "opaque-id",
                ProjectionContext(
                    day,
                    day + 172_800_000,
                    day,
                    day + 172_800_000,
                    ZoneInfo("UTC"),
                    {},
                    lambda *_args: (None, "", "", None),
                    session_bounds=bounds,
                ),
            )
        )

    [(row, variant)] = project((day, day + 86_400_000))
    assert row[0] == "opaque-id"
    assert row[1] != "private-id"
    assert row[2:5] == ("2024-01-02", 1, "WALK")
    assert variant is None
    assert project((day, day)) == []
    assert project(None) == []

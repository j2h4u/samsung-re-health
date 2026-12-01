from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


class CalendarSchedule:
    def __init__(self, zone: str, times: tuple[time, ...]) -> None:
        if not times or any(t.tzinfo is not None for t in times):
            raise ValueError("schedule requires at least one naive local time")
        self.zone = ZoneInfo(zone)
        self.times = times

    def _slots(self, now: datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        day = now.astimezone(self.zone).date()
        for offset in (-2, -1, 0, 1, 2):
            for local_time in self.times:
                naive = datetime.combine(day + timedelta(days=offset), local_time)
                for fold in (0, 1):
                    local = naive.replace(tzinfo=self.zone, fold=fold)
                    instant = local.astimezone(UTC)
                    if instant.astimezone(self.zone).replace(tzinfo=None) == naive:
                        yield instant

    def latest_slot(self, now: datetime) -> datetime:
        return max(slot for slot in self._slots(now) if slot <= now)

    def next_slot(self, now: datetime) -> datetime:
        return min(slot for slot in self._slots(now) if slot > now)

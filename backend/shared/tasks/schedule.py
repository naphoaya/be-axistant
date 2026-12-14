"""When a scheduled task runs.

Every time is Thai time (Asia/Bangkok, UTC+7 all year, no daylight saving), stored and returned in UTC.
Frequencies cover the SRS (daily, weekly, every N days) and the GBS Chat prototype (monthly,
quarterly). With holiday "skip" a run that falls on a Saturday, Sunday or a listed holiday moves to the
next working day; two runs that land on the same day become one.
"""

from __future__ import annotations

import calendar
import json
import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

BANGKOK = timezone(timedelta(hours=7), "Asia/Bangkok")
TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
QUARTER_MONTHS = (1, 4, 7, 10)  # the month after each quarter ends
HORIZON_DAYS = 800  # far enough for a quarterly schedule plus holiday shifts
THAI_MONTHS = (
    "มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
    "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม",
)


class Schedule(BaseModel):
    frequency: Literal["daily", "weekly", "every_n_days", "monthly", "quarterly"] = "weekly"
    time: str = "08:00"  # HH:MM, Thai time
    weekdays: list[int] = Field(default_factory=lambda: [0])  # weekly: 0 = Monday ... 6 = Sunday
    interval_days: int = Field(1, ge=1, le=365)  # every_n_days, counted from start_date
    day: str = "1"  # monthly and quarterly: "1" to "31" (a short month uses its last day) or "last"
    start_date: date | None = None  # no run before this Thai date; also the first day of every_n_days
    holiday: Literal["skip", "none"] = "none"

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        if not TIME.fullmatch(value or ""):
            raise ValueError("time must be HH:MM (00:00 to 23:59)")
        return value

    @field_validator("weekdays")
    @classmethod
    def _weekdays(cls, value: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in value):
            raise ValueError("weekdays are 0 (Monday) to 6 (Sunday)")
        return sorted(set(value))

    @field_validator("day")
    @classmethod
    def _day(cls, value: str) -> str:
        value = str(value).strip().lower()
        if value != "last" and not (value.isdigit() and 1 <= int(value) <= 31):
            raise ValueError('day must be "1" to "31" or "last"')
        return value if value == "last" else str(int(value))

    @model_validator(mode="after")
    def _weekly_needs_days(self) -> Schedule:
        if self.frequency == "weekly" and not self.weekdays:
            raise ValueError("a weekly schedule needs at least one weekday")
        return self

    def _is_run_day(self, day: date) -> bool:
        if self.start_date and day < self.start_date:
            return False
        if self.frequency == "daily":
            return True
        if self.frequency == "weekly":
            return day.weekday() in self.weekdays
        if self.frequency == "every_n_days":
            return ((day - (self.start_date or day)).days % self.interval_days) == 0
        if self.frequency == "quarterly" and day.month not in QUARTER_MONTHS:
            return False
        last = calendar.monthrange(day.year, day.month)[1]
        wanted = last if self.day == "last" else min(int(self.day), last)
        return day.day == wanted

    def next_runs(self, after: datetime, count: int = 1, holidays: frozenset[date] = frozenset()) -> list[datetime]:
        """The next `count` run times (UTC) strictly after `after`."""
        hour, minute = (int(x) for x in self.time.split(":"))
        local = after.astimezone(BANGKOK).date()
        # A skipped holiday moves a run forward, so a run day a little before `after` can still be ahead
        day = max(local - timedelta(days=14), self.start_date or date.min)
        runs: list[datetime] = []
        for _ in range(HORIZON_DAYS):
            if self._is_run_day(day):
                run_day = next_working_day(day, holidays) if self.holiday == "skip" else day
                at = datetime.combine(run_day, time(hour, minute), BANGKOK).astimezone(UTC)
                if at > after and at not in runs:
                    runs.append(at)
            if len(runs) >= count and day > runs[-1].astimezone(BANGKOK).date() + timedelta(days=14):
                break
            day += timedelta(days=1)
        return sorted(runs)[:count]

    def next_run(self, after: datetime, holidays: frozenset[date] = frozenset()) -> datetime | None:
        runs = self.next_runs(after, 1, holidays)
        return runs[0] if runs else None


def period_days(schedule: Schedule) -> int:
    """Days a first run looks back, when there is no earlier successful run to start from."""
    return {"daily": 1, "weekly": 7, "every_n_days": schedule.interval_days, "monthly": 30, "quarterly": 91}[schedule.frequency]


def next_working_day(day: date, holidays: frozenset[date]) -> date:
    while day.weekday() >= 5 or day in holidays:
        day += timedelta(days=1)
    return day


def load_holidays(path: str | None) -> frozenset[date]:
    """A JSON list of "YYYY-MM-DD" strings or {"date": "YYYY-MM-DD", "name": ...} objects."""
    if not path:
        return frozenset()
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("holidays", []) if isinstance(data, dict) else data
    return frozenset(date.fromisoformat(i["date"] if isinstance(i, dict) else i) for i in items)


def thai_date(at: datetime, with_time: bool = False) -> str:
    """13 ธันวาคม 2569 (เวลา 08:00 น.)"""
    local = at.astimezone(BANGKOK)
    text = f"{local.day} {THAI_MONTHS[local.month - 1]} {local.year + 543}"
    return f"{text} เวลา {local:%H:%M} น." if with_time else text


def describe(schedule: Schedule) -> str:
    """Thai text of a schedule, as the task list shows it."""
    weekday_names = ("จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์")
    day = "วันสุดท้าย" if schedule.day == "last" else f"วันที่ {schedule.day}"
    text = {
        "daily": "ทุกวัน",
        "weekly": "ทุกวัน" + " ".join(weekday_names[d] for d in schedule.weekdays),
        "every_n_days": f"ทุก {schedule.interval_days} วัน",
        "monthly": f"ทุกเดือน {day}",
        "quarterly": f"ทุกไตรมาส {day} ของเดือนถัดไป",
    }[schedule.frequency]
    text += f" เวลา {schedule.time} น."
    if schedule.holiday == "skip":
        text += " (ข้ามวันหยุด)"
    return text

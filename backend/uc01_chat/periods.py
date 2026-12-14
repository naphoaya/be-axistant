"""Report periods in file names, so copies of one report for different months can be told apart.

Monthly copies of a report (202512.xlsx, 202605.xlsx and 202610.xlsx, or "... Actual_Apr26" and
"... Actual_May26") have almost the same text, and a later copy often repeats the earlier months.
Search ranks such copies in no useful order, and the index has no date to sort them by. The period in
the file name is shown to the knowledge agent and the composer, and the retriever orders the copies of
a series: the newest first when the query names no period, so it is answered from the latest report,
and otherwise the report of the latest period the query names (or the nearest one before it) first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from backend.shared.models import Evidence

THAI_ABBR = ("ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
THAI_FULL = (
    "มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
    "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม",
)
ENGLISH_ABBR = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

# 202610, 2026-10, 2026_10: a year from 2000 and a month, not inside a longer number
NUMERIC = re.compile(r"(?<!\d)(20\d{2})[-_. ]?(0[1-9]|1[0-2])(?!\d)")
# Oct26, Oct 2026, October-26: a whole month word, so "Marketing 2024" is not March
ENGLISH = re.compile(
    r"(?<![a-z])(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?![a-z])\.?[-_ ]?((?:20)?\d{2})(?!\d)",
    re.I,
)
# ต.ค. 69, ต.ค.-69, พฤศจิกายน 2568: Buddhist years, or a Christian year written in full
THAI = re.compile(
    "(" + "|".join(re.escape(m) for m in (*THAI_FULL, *THAI_ABBR)) + r")\s*-?\s*((?:25|20)?\d{2})(?!\d)"
)
# 4M/26: the first four months of 2026, as accounting reports write cumulative periods. Queries only.
CUMULATIVE = re.compile(r"(?<![\w.])(1[0-2]|[1-9])\s*M\s*/\s*((?:20)?\d{2})(?!\d)", re.I)


@dataclass(frozen=True)
class Period:
    year: int  # Christian era
    month: int
    series: str  # folder and file name without the period: copies of one report share it

    @property
    def key(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def label(self) -> str:
        return f"{THAI_ABBR[self.month - 1]} {self.year + 543} ({self.key})"


def _english(m: re.Match) -> tuple[int, int]:
    year = int(m.group(2))
    return (year if year >= 100 else 2000 + year), ENGLISH_ABBR.index(m.group(1)[:3].lower()) + 1


def _thai(m: re.Match) -> tuple[int, int]:
    word, year = m.group(1), int(m.group(2))
    month = (THAI_FULL.index(word) if word in THAI_FULL else THAI_ABBR.index(word)) + 1
    if year < 100:
        year += 2500
    return (year - 543 if year >= 2400 else year), month


PATTERNS = (
    (NUMERIC, lambda m: (int(m.group(1)), int(m.group(2)))),
    (ENGLISH, _english),
    (THAI, _thai),
)


def _series(folder: str, name: str, start: int, end: int) -> str:
    rest = f"{name[:start]}<period>{name[end:]}".casefold()
    rest = re.sub(r"\d+", "#", rest)  # a run date such as _120526 differs between the copies
    return f"{folder.casefold()}/{' '.join(rest.split())}"


def file_period(path: str) -> Period | None:
    """The month a file name refers to, or None. Only the file name is read, not its folders."""
    if not path:
        return None
    p = PurePosixPath(path.replace("\\", "/"))
    for pattern, convert in PATTERNS:
        m = pattern.search(p.name)
        if m:
            year, month = convert(m)
            if 1990 <= year <= 2100:
                return Period(year, month, _series(str(p.parent), p.name, m.start(), m.end()))
    return None


def evidence_period(ev: Evidence) -> Period | None:
    return file_period(ev.filepath or ev.title)


def _cumulative(m: re.Match) -> tuple[int, int]:
    year = int(m.group(2))
    return (year if year >= 100 else 2000 + year), int(m.group(1))


def latest_mentioned(text: str) -> int | None:
    """The latest month a query names, as year * 12 + month, or None when it names none."""
    found = []
    for pattern, convert in (*PATTERNS, (CUMULATIVE, _cumulative)):
        for m in pattern.finditer(text or ""):
            year, month = convert(m)
            if 1990 <= year <= 2100:
                found.append(year * 12 + month)
    return max(found, default=None)


def by_period(evidence: list[Evidence], query: str = "") -> list[Evidence]:
    """Copies of one report series moved together to where the series first appears. With no period in
    the query the newest comes first. Otherwise the copy of the latest period the query names comes
    first, then the older ones, newest first, then the later ones, nearest first: a later report often
    repeats the month asked, but the report of that month is the one people quote. Other evidence keeps
    its order, and so do the parts of one file."""
    target = latest_mentioned(query)
    ranks: dict[object, int] = {}
    keyed = []
    for i, ev in enumerate(evidence):
        period = evidence_period(ev)
        if period is None:
            keyed.append((ranks.setdefault(("item", i), i), 0, 0, i, ev))
            continue
        month = period.year * 12 + period.month
        later = target is not None and month > target
        keyed.append((ranks.setdefault(period.series, i), int(later), month if later else -month, i, ev))
    keyed.sort(key=lambda item: item[:4])
    return [item[4] for item in keyed]

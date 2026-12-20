"""R2 packing cutoffs, delivery boxes and ISO week strings, all in the kitchen's time zone.

Nothing here reads the machine clock: every function takes the moment it reasons about.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def day_index(value: Any) -> int | None:
    s = str(value or "").strip().lower()[:3]
    return DAYS.index(s) if s in DAYS else None


def parse_cutoff(spec: Any) -> tuple[int, time] | None:
    """"sun 18:00" -> (6, 18:00)."""
    m = re.match(r"^\s*([a-zA-Z]{3})[a-zA-Z]*\s+(\d{1,2}):(\d{2})\s*$", str(spec or ""))
    if not m:
        return None
    wd = day_index(m.group(1))
    if wd is None:
        return None
    return wd, time(int(m.group(2)), int(m.group(3)))


def cutoff_map(params: dict, kitchen: dict | None, pinned: set[str] | frozenset = frozenset()
               ) -> dict[str, tuple[int, time]]:
    """Delivery day -> (cutoff weekday, cutoff time). Params ``<day>_cutoff`` (R2) are the base;
    kitchen_get_cutoffs (the live system R2 says to read) wins where it answers, except for ``pinned`` days
    whose cutoff a change order moved (the rule set in force decides those)."""
    out: dict[str, tuple[int, time]] = {}
    for key, spec in params.items():
        m = re.match(r"^([a-z]{3})_cutoff$", str(key))
        if m and m.group(1) in DAYS:
            c = parse_cutoff(spec)
            if c:
                out[m.group(1)] = c
    k = (kitchen or {}).get("cutoffs") if isinstance(kitchen, dict) else None
    if isinstance(k, dict):
        for day, spec in k.items():
            c = parse_cutoff(spec)
            d = str(day).lower()[:3]
            if c and d in DAYS and not (d in pinned and d in out):
                out[d] = c
    return out


def _last_sunday(year: int, month: int) -> date:
    d = date(year, month, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


class EuWesternTime(tzinfo):
    """Europe/Dublin (and London/Lisbon) without a time-zone database: UTC+0 in winter, UTC+1 in summer,
    switching at 01:00 UTC on the last Sunday of March and of October (EU rule). Used only when the
    runtime has no tz data (the release gate's container), so cutoffs and weeks still read right."""

    def __init__(self, key: str):
        self.key = key

    def _bounds_utc(self, year: int) -> tuple[datetime, datetime]:
        return (datetime.combine(_last_sunday(year, 3), time(1)), datetime.combine(_last_sunday(year, 10), time(1)))

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        start, end = self._bounds_utc(dt.year)
        wall = dt.replace(tzinfo=None, fold=0)
        # spring forward: wall 01:00-02:00 does not exist (read as summer time); fall back: wall 01:00-02:00
        # happens twice (fold=0 summer, fold=1 winter)
        if start <= wall < end:
            return timedelta(hours=1)
        if end <= wall < end + timedelta(hours=1) and not dt.fold:
            return timedelta(hours=1)
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return self.utcoffset(dt)

    def tzname(self, dt: datetime | None) -> str:
        return "IST" if self.utcoffset(dt) else "GMT"

    def fromutc(self, dt: datetime) -> datetime:
        u = dt.replace(tzinfo=None)
        start, end = self._bounds_utc(u.year)
        if start <= u < end:
            return (u + timedelta(hours=1)).replace(tzinfo=self)
        fold = 1 if end <= u < end + timedelta(hours=1) else 0
        return u.replace(tzinfo=self, fold=fold)

    def __repr__(self) -> str:
        return f"EuWesternTime({self.key!r})"


_EU_WESTERN = {"europe/dublin", "europe/london", "europe/lisbon", "eire", "gb", "portugal"}
_ZONES: dict[str, tzinfo] = {}


def zone(name: str | None) -> tzinfo:
    """The named zone. Works without the system tz database: UTC is built in, Irish time has a rule-based
    fallback; an unknown zone falls back to UTC."""
    key = str(name or "UTC").strip() or "UTC"
    if key in _ZONES:
        return _ZONES[key]
    z: tzinfo
    if key.upper() in ("UTC", "Z", "GMT", "ETC/UTC", "ETC/GMT"):
        z = timezone.utc
    else:
        try:
            z = ZoneInfo(key)
        except Exception:
            z = EuWesternTime(key) if key.lower() in _EU_WESTERN else timezone.utc
    _ZONES[key] = z
    return z


def to_dt(value: Any, naive_tz: str | None = "UTC") -> datetime | None:
    """ISO value -> aware datetime. A naive value (or a bare date) is read in ``naive_tz``."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=zone(naive_tz))
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
        except ValueError:
            return None
        dt = datetime(d.year, d.month, d.day)
    return dt if dt.tzinfo else dt.replace(tzinfo=zone(naive_tz))


def cutoff_for(box: date, spec: tuple[int, time], tz: str) -> datetime:
    """The packing cutoff (local, aware) of the box delivered on ``box``."""
    wd, t = spec
    back = (box.weekday() - wd) % 7 or 7
    d = box - timedelta(days=back)
    return datetime.combine(d, t, tzinfo=zone(tz))


def first_box_on_or_after(d: date, day: str) -> date:
    idx = day_index(day)
    return d + timedelta(days=(idx - d.weekday()) % 7)


def box_for_change(
    at_local: datetime, day: str, cutoffs: dict[str, tuple[int, time]], tz: str, shift_weeks: int = 1
) -> tuple[date, bool, date] | None:
    """R2: (box the change applies to, past_cutoff, the upcoming box).

    The upcoming box is the next delivery on ``day`` (today included). A change before its cutoff
    applies to it; at or after the cutoff (D4: 18:00:00 is closed) it applies ``shift_weeks`` later.
    """
    d = str(day or "").lower()[:3]
    if d not in cutoffs:
        return None
    upcoming = first_box_on_or_after(at_local.date(), d)
    if at_local < cutoff_for(upcoming, cutoffs[d], tz):
        return upcoming, False, upcoming
    return upcoming + timedelta(days=7 * max(int(shift_weeks), 1)), True, upcoming


def iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_start(week: str) -> date | None:
    m = re.match(r"^(\d{4})-W(\d{2})$", week or "")
    if not m:
        return None
    try:
        return date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    except ValueError:
        return None


def box_label(d: date) -> str:
    return f"{DAY_NAMES[d.weekday()]} {d.day} {d.strftime('%B')}"


MONTHS = {
    m: i + 1
    for i, ms in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ]
    )
    for m in ms
}
_MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_NUMW = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "a couple of": 2}


def parse_when(text: str, ref: date, base_box: date | None = None) -> date | None:
    """An explicit date or ISO week in customer text -> a date (year inferred from ``ref``).

    "for N weeks" counts from ``base_box`` (the first affected box). None if nothing clear."""
    t = (text or "").lower()
    m = re.search(r"\b(\d{4})-w(\d{1,2})\b", t)
    if m:
        try:
            return date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
        except ValueError:
            return None
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.search(r"\b(?:week|wk)\s*(?:no\.?\s*|number\s*|#\s*)?(\d{1,2})\b|\bw(\d{1,2})\b", t)
    if m:
        n = int(m.group(1) or m.group(2))
        y0, w0, _ = ref.isocalendar()
        for y in ((y0, y0 + 1) if n < w0 - 2 else (y0,)):
            try:
                cand = date.fromisocalendar(y, n, 1)
            except ValueError:
                continue
            if cand >= ref - timedelta(days=14):
                return cand
        return None
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t)  # Irish d/m(/y)
    if m:
        dd, mm = int(m.group(1)), int(m.group(2))
        years = [int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)] if m.group(3) else [ref.year, ref.year + 1]
        for y in years:
            try:
                cand = date(y, mm, dd)
            except ValueError:
                return None
            if m.group(3) or cand >= ref - timedelta(days=14):
                return cand
        return None
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON + r"\b", t) or None
    day = mon = None
    if m:
        day, mon = int(m.group(1)), MONTHS.get(m.group(2)[:3])
    else:
        m = re.search(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b", t)
        if m:
            day, mon = int(m.group(2)), MONTHS.get(m.group(1)[:3])
    if day and mon:
        for y in (ref.year, ref.year + 1):
            try:
                cand = date(y, mon, day)
            except ValueError:
                return None
            if cand >= ref - timedelta(days=14):
                return cand
        return None
    m = re.search(r"\b(?:for|in|after)\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|a couple of)\s+weeks?\b", t)
    if m and base_box is not None:
        n = int(m.group(1)) if m.group(1).isdigit() else _NUMW[m.group(1)]
        return base_box + timedelta(days=7 * n)
    return None

"""Is a place open at a given time? Reads the common forms of OSM `opening_hours`
("Mo-Fr 07:00-16:30; Sa 07:00-17:00; Su off", "24/7", "Fr,Sa 07:00-01:00").

Anything it doesn't fully understand (months, sunrise, comments) is "unknown", never a
guess. Public-holiday rules are skipped: this doesn't know which days are holidays.
"""
from __future__ import annotations

import datetime as dt
import re

DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
_DAY = "(?:Mo|Tu|We|Th|Fr|Sa|Su|PH|SH)"
_RULE = re.compile(rf"^({_DAY}(?:\s*[-,]\s*{_DAY})*)?\s*:?\s*(.*)$")
_SPAN = re.compile(r"^(\d{1,2}):(\d\d)\s*-\s*(\d{1,2}):(\d\d)$")


def _days(text) -> set:
    """'Mo-We,Sa' -> {0, 1, 2, 5}; holidays are left out."""
    out = set()
    for part in text.replace(" ", "").split(","):
        a, _, b = part.partition("-")
        if a not in DAYS or (b and b not in DAYS):
            if a in ("PH", "SH") and not b:
                continue
            raise ValueError(part)
        i, j = DAYS.index(a), DAYS.index(b or a)
        out |= {k % 7 for k in range(i, (j if j >= i else j + 7) + 1)}
    return out


def week(text: str) -> list | None:
    """[[(open minute, close minute), ...] per weekday, Monday first]; None = can't read
    it. A close past midnight is over 1440."""
    text = (text or "").strip()
    if not text:
        return None
    out: list = [[] for _ in range(7)]
    try:
        for rule in text.split(";"):
            if not rule.strip():
                continue
            # "Mo-Fr 07:00-16:00, Sa 08:00-14:00": a comma after a time starts a new
            # rule that adds to the ones before; after ";" a rule replaces them
            for part in re.split(rf"(?<=\d\d)\s*,\s*(?={_DAY})", rule.strip()):
                days, times = _RULE.match(part.strip()).groups()
                which = _days(days) if days else set(range(7))
                if times.lower() in ("off", "closed"):
                    spans = []
                elif times == "24/7" or (days and not times):
                    spans = [(0, 1440)]
                else:
                    spans = []
                    for s in times.split(","):
                        h1, m1, h2, m2 = map(int, _SPAN.match(s.strip()).groups())
                        a, b = h1 * 60 + m1, h2 * 60 + m2
                        spans.append((a, b if b > a else b + 1440))
                for d in which:
                    out[d] = spans
    except (ValueError, AttributeError):
        return None
    return out


def closes(text: str, when: dt.datetime):
    """When the place open at `when` next closes; False = closed then; None = unknown."""
    wk = week(text)
    if wk is None:
        return None
    midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
    for back in (0, 1):                              # yesterday's late closing counts
        day = midnight - dt.timedelta(days=back)
        for a, b in wk[day.weekday()]:
            start, end = day + dt.timedelta(minutes=a), day + dt.timedelta(minutes=b)
            if start <= when < end:
                for _ in range(7):                   # open through midnight into the next
                    more = [q for p, q in wk[end.weekday()]
                            if p == 0] if (end.hour, end.minute) == (0, 0) else []
                    if not more:
                        break
                    end += dt.timedelta(minutes=max(more))
                return end
    return False

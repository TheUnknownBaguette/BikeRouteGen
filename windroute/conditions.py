"""Riding conditions beyond the wind: temperature, rain, ice, daylight, and the best time
to start (Open-Meteo, free, no key).

Its own small request and cache: the planner's wind read covers seven points and only
needs the wind, so this doesn't widen it. All times are local wall-clock at the place.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
from dataclasses import dataclass, field

import requests

from .geometry import compass_label
from .wind import (FORECAST_CACHE_TTL_S, FORECAST_URL, GUST_WARN_MPH, OPEN_METEO_TIMEOUT_S,
                   OPEN_METEO_TRIES, SUSTAINED_WARN_MPH)

MAX_RANGE_DAYS = 7
FORECAST_DAYS = 9             # a 7-day range plus the ride that starts at its end
ICE_LOOKBACK_H = 12           # wet this long before a freezing hour can still be ice
WET_IN = 0.01                 # rain in an hour that wets the road
FREEZING_F = 32.0
_HOURLY = {"temp_f": "temperature_2m", "feels_f": "apparent_temperature",
           "precip_pct": "precipitation_probability", "precip_in": "precipitation",
           "wind_mph": "wind_speed_10m", "gust_mph": "wind_gusts_10m",
           "from_deg": "wind_direction_10m"}
_cache: dict = {}             # (lat, lng) -> (stored_at, Forecast)
_lock = threading.Lock()


@dataclass
class Limits:
    """When to warn. The defaults are the owner's lines."""
    gust_mph: float = GUST_WARN_MPH
    wind_mph: float = SUSTAINED_WARN_MPH
    feels_f: float = 35.0
    rain_pct: float = 50.0
    rain_in: float = 0.05     # this much over the ride is a wet ride, whatever the chance


@dataclass
class Forecast:
    rows: list                # hourly dicts: time (datetime) + the _HOURLY keys
    sun: dict = field(default_factory=dict)      # date -> (sunrise, sunset) datetimes
    utc_offset_s: int = 0

    def now(self) -> dt.datetime:
        """The time now where the ride is (the server's own clock is UTC)."""
        utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        return utc + dt.timedelta(seconds=self.utc_offset_s)

    def during(self, start, end) -> list:
        """The hourly rows a ride from `start` to `end` touches."""
        hour = dt.timedelta(hours=1)
        return [r for r in self.rows if r["time"] < end and r["time"] + hour > start]


def get_forecast(lat, lng) -> Forecast:
    """The forecast here, yesterday included (ice needs last night's rain). Raises
    requests.RequestException / ValueError when it can't be fetched."""
    key = (round(lat, 2), round(lng, 2))
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < FORECAST_CACHE_TTL_S:
            return hit[1]
    params = {"latitude": f"{lat:.4f}", "longitude": f"{lng:.4f}",
              "hourly": ",".join(_HOURLY.values()), "daily": "sunrise,sunset",
              "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
              "precipitation_unit": "inch", "timezone": "auto",
              "past_days": 1, "forecast_days": FORECAST_DAYS}
    for left in range(OPEN_METEO_TRIES - 1, -1, -1):
        try:
            r = requests.get(FORECAST_URL, params=params, timeout=OPEN_METEO_TIMEOUT_S)
            r.raise_for_status()
            break
        except requests.RequestException:
            if not left:
                raise
    fc = parse(r.json())
    with _lock:
        _cache[key] = (time.monotonic(), fc)
        while len(_cache) > 64:
            del _cache[min(_cache, key=lambda k: _cache[k][0])]
    return fc


def parse(data: dict) -> Forecast:
    h, d = data.get("hourly") or {}, data.get("daily") or {}
    if not h.get("time"):
        raise ValueError("the forecast came back empty")
    rows = []
    for i, t in enumerate(h["time"]):
        row = {"time": dt.datetime.fromisoformat(t)}
        for k, name in _HOURLY.items():
            vals = h.get(name) or []
            row[k] = vals[i] if i < len(vals) else None
        if row["temp_f"] is not None and row["wind_mph"] is not None:
            rows.append(row)
    sun = {dt.date.fromisoformat(day): (dt.datetime.fromisoformat(up),
                                        dt.datetime.fromisoformat(down))
           for day, up, down in zip(d.get("time") or [], d.get("sunrise") or [],
                                    d.get("sunset") or []) if up and down}
    return Forecast(rows, sun, int(data.get("utc_offset_seconds") or 0))


def _max(rows, key, default=0.0):
    return max((r[key] for r in rows if r[key] is not None), default=default)


def _amount(rows) -> float:
    """Inches of rain (or melted snow) forecast over these hours."""
    return round(sum(r["precip_in"] or 0.0 for r in rows), 2)


def _feels(row):
    return row["feels_f"] if row["feels_f"] is not None else row["temp_f"]


def icy(fc: Forecast, rows) -> bool:
    """Any of these hours freezing with something wet in the ICE_LOOKBACK_H before."""
    for r in rows:
        if r["temp_f"] <= FREEZING_F:
            since = r["time"] - dt.timedelta(hours=ICE_LOOKBACK_H)
            if any(q["precip_in"] and q["precip_in"] >= WET_IN for q in fc.rows
                   if since <= q["time"] <= r["time"]):
                return True
    return False


def _clock(t: dt.datetime) -> str:
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def problems(fc: Forecast, start, end, lim: Limits, daylight=True) -> dict:
    """What's wrong with riding from start to end: {kind: sentence}, worst facts in it.
    `daylight` also checks the finish against sunset and the start against sunrise."""
    rows = fc.during(start, end)
    out: dict = {}
    if not rows:
        return out
    gust, wind = _max(rows, "gust_mph"), _max(rows, "wind_mph")
    if gust >= lim.gust_mph:
        out["gusts"] = f"gusts to {gust:.0f} mph"
    if wind >= lim.wind_mph:
        out["wind"] = f"sustained wind up to {wind:.0f} mph"
    cold = min(_feels(r) for r in rows)
    if cold < lim.feels_f:
        out["cold"] = f"feels like {cold:.0f} F at the coldest"
    pct, amount = _max(rows, "precip_pct"), _amount(rows)
    if pct >= lim.rain_pct or amount >= lim.rain_in:
        out["rain"] = f"{pct:.0f}% chance of rain or snow" + (
            f", {amount:.2f} in" if amount >= WET_IN else "")
    if icy(fc, rows):
        out["ice"] = "possible ice: freezing after rain or snow"
    if daylight:
        up, down = fc.sun.get(start.date(), (None, None))
        if down is not None and end > down:
            out["dark"] = f"finishes after sunset ({_clock(down)})"
        elif up is not None and start < up:
            out["dark"] = f"starts before sunrise ({_clock(up)})"
    return out


# How much each problem costs a start time, next to the everyday comfort terms below
_PROBLEM_COST = {"gusts": 40, "wind": 30, "cold": 25, "rain": 40, "ice": 70, "dark": 60}
DARK_OK_COST = 20             # ... in the dark when the rider said that's fine
RAIN_COST_PER_IN = 100.0      # on top of the chance: 0.1 in costs 10 points ...
RAIN_COST_MAX = 40.0          # ... up to this
WIND_FREE_MPH = 8.0
COMFORT_F = (50.0, 85.0)
SAME_SPELL_H = 3              # suggested starts are at least this far apart


def _scored(fc: Forecast, ride_min, first, last, lim, allow_dark) -> list:
    """Every hour a ride could start in the range: [(cost, start, end, rows, problems)]."""
    ride = dt.timedelta(minutes=ride_min)
    now = fc.now()
    horizon = fc.rows[-1]["time"] + dt.timedelta(hours=1) if fc.rows else now
    found = []
    for r in fc.rows:
        start, end = r["time"], r["time"] + ride
        if start < first or start > last or start < now or end > horizon:
            continue
        rows = fc.during(start, end)
        bad = problems(fc, start, end, lim)
        cold, hot = min(_feels(q) for q in rows), max(_feels(q) for q in rows)
        wind = sum(q["wind_mph"] for q in rows) / len(rows)
        cost = (sum(DARK_OK_COST if k == "dark" and allow_dark else _PROBLEM_COST[k]
                    for k in bad)
                + 1.5 * max(0.0, wind - WIND_FREE_MPH)
                + 0.5 * max(0.0, _max(rows, "gust_mph") - 15.0)
                + 0.8 * max(0.0, COMFORT_F[0] - cold) + 0.8 * max(0.0, hot - COMFORT_F[1])
                + 0.4 * _max(rows, "precip_pct")
                + min(RAIN_COST_MAX, RAIN_COST_PER_IN * _amount(rows)))
        found.append((cost, start, end, rows, bad))
    return sorted(found, key=lambda f: (f[0], f[1]))


def _score(cost) -> int:
    return max(0, round(100 - cost))


def best_windows(fc: Forecast, ride_min: float, first: dt.datetime, last: dt.datetime,
                 lim: Limits | None = None, top: int = 5, allow_dark: bool = False) -> list:
    """The best hours to start a ride of `ride_min` between `first` and `last`, best
    first: [{"start", "end", "score", "precip_in", "reason", "problems"}]. Only good ones,
    so maybe fewer than `top` or none (`why_none`): starts that score 0 are left out, and
    unless `allow_dark` those before sunrise or finishing after sunset. So are starts
    already past, and those the forecast doesn't cover to the finish."""
    out: list = []
    for cost, start, end, rows, bad in _scored(fc, ride_min, first, last, lim or Limits(),
                                               allow_dark):
        if len(out) >= top or not _score(cost):
            break
        if "dark" in bad and not allow_dark:
            continue
        if any(abs((start - w["start"]).total_seconds()) < SAME_SPELL_H * 3600 for w in out):
            continue
        out.append({"start": start, "end": end, "score": _score(cost),
                    "precip_in": _amount(rows),
                    "reason": _reason(fc, start, end, rows, bad), "problems": bad})
    return out


def why_none(fc: Forecast, ride_min: float, first: dt.datetime, last: dt.datetime,
             lim: Limits | None = None, allow_dark: bool = False) -> str:
    """One line on why `best_windows` found nothing."""
    found = _scored(fc, ride_min, first, last, lim or Limits(), allow_dark)
    if not found:
        return "No start in that range is still ahead and covered by the forecast."
    lit = [f for f in found if allow_dark or "dark" not in f[4]]
    if not lit:
        return (f"No {ride_min:.0f} min ride fits in the daylight left in that range "
                f"(allow_dark includes rides in the dark).")
    _, start, end, rows, bad = lit[0]
    return (f"No good start in that range; the least bad is {start:%a %b} {start.day} at "
            f"{_clock(start)}: {', '.join(bad.values()) or _reason(fc, start, end, rows, bad)}.")


def _reason(fc, start, end, rows, bad) -> str:
    """One line: 'dry, feels 41-46 F, 9 mph SW wind (gusts 17), back 2:10 before sunset'."""
    lo, hi = min(_feels(r) for r in rows), max(_feels(r) for r in rows)
    pct, amount = _max(rows, "precip_pct"), _amount(rows)
    mid = rows[len(rows) // 2]
    wind = sum(r["wind_mph"] for r in rows) / len(rows)
    bits = ["dry" if pct < 20 and amount < WET_IN else f"{pct:.0f}% chance of rain"
            + (f", {amount:.2f} in" if amount >= WET_IN else ""),
            f"feels {lo:.0f} F" if round(lo) == round(hi) else f"feels {lo:.0f} to {hi:.0f} F",
            f"{wind:.0f} mph {compass_label(mid['from_deg'] or 0)} wind "
            f"(gusts {_max(rows, 'gust_mph'):.0f})"]
    down = fc.sun.get(start.date(), (None, None))[1]
    if "ice" in bad:
        bits.append("possible ice")
    if "dark" in bad:
        bits.append(bad["dark"])
    elif down is not None:
        left = int((down - end).total_seconds() // 60)
        bits.append(f"back {left // 60}:{left % 60:02d} before sunset")
    return ", ".join(bits)

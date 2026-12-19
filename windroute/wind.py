"""Wind forecast + historical wind (Open-Meteo primary, US NWS fallback)."""
from __future__ import annotations

import datetime as dt
import math
import re
import threading
import time

import requests

from .geocode import USER_AGENT
from .geometry import COMPASS_16, _destination
from .models import Wind, WindField


FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"


# Wind-field sampling: the start plus a ring of points around it, so a route's
# far side can see a different wind than the start (lake breezes, fronts). The
# ring sits at ~1/3 of the ride distance (about where a loop's far side is).
FIELD_RING_POINTS = 6
FIELD_RING_FRAC = 1.0 / 3.0
FIELD_RING_MIN_KM = 3.0
FIELD_RING_STEP_KM = 5.0     # ring radius rounded to this, so replans at a nearby
                             # distance reuse the cached forecast (wind barely changes
                             # over a few km)
FIELD_HOURS_BEFORE = 1        # hours of forecast kept before the start ...
FIELD_HOURS_AFTER = 16        # ... and after it (a 250 km ride at ~10 mph)


def get_wind(lat: float, lng: float, when: dt.datetime,
             radius_km: float = None) -> Wind:
    """Wind forecast for the hour nearest `when` (naive local time).

    With `radius_km` (the ride's rough reach), the returned Wind also carries a
    `field`: hourly wind at the start and a ring of points around it, so scoring
    can use the wind you'll meet along the route as the ride goes on. Without it
    (or from the NWS fallback, which is single-point) `field` is the start-point
    hourly series or None.

    Open-Meteo is the primary source (free, no key, worldwide). If it fails — most
    notably HTTP 429 when running from a shared cloud IP that Open-Meteo throttles
    (e.g. a free hosting tier) — fall back to the US National Weather Service
    (`api.weather.gov`, keyless, US-only). Locally Open-Meteo just works and NWS is
    never touched.

    If BOTH sources fail (e.g. a non-US start when Open-Meteo is throttled — NWS
    404s outside the US), return a calm `Wind` flagged `known=False` rather than
    letting the exception kill the whole plan. `evaluate` neutralizes the wind term
    for an unknown wind and the planner surfaces a note, so a route still comes back.
    """
    fetch_errors = (requests.RequestException, ValueError, KeyError, IndexError)
    try:
        return _wind_from_open_meteo(lat, lng, when, radius_km)
    except fetch_errors:
        pass
    try:
        return _wind_from_nws(lat, lng, when)
    except fetch_errors:
        return Wind(direction_from_deg=0.0, speed_mph=0.0, gust_mph=0.0,
                    valid_time="", known=False)


# A forecast is reused for this long by any plan from (nearly) the same start and
# reach: replans and "Edit plan" skip the fetch. Open-Meteo updates hourly.
FORECAST_CACHE_TTL_S = 20 * 60
FORECAST_CACHE_MAX = 64
_forecast_cache: dict = {}                    # key -> (stored_at, hourlies)
_forecast_lock = threading.Lock()
OPEN_METEO_TIMEOUT_S = 6     # it answers in ~1 s; a slow moment is better retried
OPEN_METEO_TRIES = 2


_forecast_inflight: dict = {}                 # key -> Event set when that fetch ends


def _open_meteo_hourlies(points):
    """Hourly forecast per point, from the shared cache when fresh. A fetch already
    running for the same points (a prefetch, or a parallel plan) is joined rather
    than repeated."""
    key = tuple((round(a, 3), round(b, 3)) for a, b in points)
    with _forecast_lock:
        hit = _forecast_cache.get(key)
        if hit and time.monotonic() - hit[0] < FORECAST_CACHE_TTL_S:
            return hit[1]
        running = _forecast_inflight.get(key)
        if running is None:
            _forecast_inflight[key] = threading.Event()
    if running is not None:
        running.wait(OPEN_METEO_TIMEOUT_S * OPEN_METEO_TRIES + 1)
        with _forecast_lock:
            hit = _forecast_cache.get(key)
        if hit:
            return hit[1]
        return _fetch_open_meteo(points, key)   # the joined fetch failed: try ourselves
    try:
        return _fetch_open_meteo(points, key)
    finally:
        with _forecast_lock:
            _forecast_inflight.pop(key).set()


def _fetch_open_meteo(points, key):
    last = None
    for _ in range(OPEN_METEO_TRIES):
        try:
            r = requests.get(
                FORECAST_URL,
                params={
                    # Open-Meteo takes comma-separated coordinates for several
                    # locations in one request and returns a list (one per location).
                    "latitude": ",".join(f"{p[0]:.4f}" for p in points),
                    "longitude": ",".join(f"{p[1]:.4f}" for p in points),
                    "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
                    "wind_speed_unit": "mph",
                    "timezone": "auto",
                    "forecast_days": 7,
                },
                timeout=OPEN_METEO_TIMEOUT_S,
            )
            r.raise_for_status()
            data = r.json()
            break
        except requests.RequestException as exc:
            last = exc
    else:
        raise last
    hourlies = [d["hourly"] for d in (data if isinstance(data, list) else [data])]
    with _forecast_lock:
        _forecast_cache[key] = (time.monotonic(), hourlies)
        if len(_forecast_cache) > FORECAST_CACHE_MAX:
            del _forecast_cache[min(_forecast_cache, key=lambda k: _forecast_cache[k][0])]
    return hourlies


def _field_points(lat, lng, radius_km=None):
    """The start plus the wind-field ring for a ride of reach `radius_km`."""
    points = [(lat, lng)]
    if radius_km:
        ring = max(FIELD_RING_MIN_KM, round(radius_km * FIELD_RING_FRAC
                                            / FIELD_RING_STEP_KM) * FIELD_RING_STEP_KM)
        points += [_destination(lat, lng, i * 360.0 / FIELD_RING_POINTS, ring)
                   for i in range(FIELD_RING_POINTS)]
    return points


def prefetch_forecast(lat: float, lng: float, radius_km: float = None):
    """Fetch (and cache) the forecast a plan from exactly (lat, lng) with this reach
    will ask for, so pressing Plan skips the wait. Raises on failure."""
    _open_meteo_hourlies(_field_points(lat, lng, radius_km))


def _wind_from_open_meteo(lat: float, lng: float, when: dt.datetime,
                         radius_km: float = None) -> Wind:
    points = _field_points(lat, lng, radius_km)
    hourlies = _open_meteo_hourlies(points)
    w = _wind_from_hourly(hourlies[0], when)
    w.field = _field_from_hourlies(points, hourlies, when)
    return w


def _field_from_hourlies(points, hourlies, when: dt.datetime):
    """Build a WindField from per-point Open-Meteo `hourly` blocks (same times),
    trimmed to the hours around the ride. None if the window has no data."""
    t0 = when.replace(minute=0, second=0, microsecond=0)
    times = [dt.datetime.fromisoformat(t) for t in hourlies[0]["time"]]
    keep = [i for i, t in enumerate(times)
            if -FIELD_HOURS_BEFORE <= (t - t0).total_seconds() / 3600 <= FIELD_HOURS_AFTER]
    keep = [i for i in keep
            if all(h["wind_speed_10m"][i] is not None
                   and h["wind_direction_10m"][i] is not None for h in hourlies)]
    if not keep:
        return None
    hours = [(times[i] - when).total_seconds() / 3600 for i in keep]
    us, vs = [], []
    for h in hourlies:
        u_row, v_row = [], []
        for i in keep:
            spd = float(h["wind_speed_10m"][i])
            rad = math.radians(float(h["wind_direction_10m"][i]))
            u_row.append(spd * math.sin(rad))
            v_row.append(spd * math.cos(rad))
        us.append(u_row)
        vs.append(v_row)
    return WindField(points=list(points), hours=hours, u=us, v=vs)


def _wind_from_nws(lat: float, lng: float, when: dt.datetime) -> Wind:
    """US National Weather Service hourly wind (keyless, US-only).

    Two calls: /points/{lat},{lng} gives the hourly-forecast URL, then that URL
    returns hourly periods with windSpeed ('10 mph' / '5 to 10 mph') and
    windDirection (a compass label). NWS requires a descriptive User-Agent and
    only covers US locations (a point outside the US 404s).
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}
    pt = requests.get(f"https://api.weather.gov/points/{lat:.4f},{lng:.4f}",
                      headers=headers, timeout=10)
    pt.raise_for_status()
    hourly_url = pt.json()["properties"]["forecastHourly"]
    fc = requests.get(hourly_url, headers=headers, timeout=10)
    fc.raise_for_status()
    periods = fc.json().get("properties", {}).get("periods") or []
    if not periods:
        raise ValueError("NWS returned no forecast periods for this location")

    target = when.replace(minute=0, second=0, microsecond=0)
    best, best_diff = None, None
    for per in periods:
        t = dt.datetime.fromisoformat(per["startTime"]).replace(tzinfo=None)
        diff = abs((t - target).total_seconds())
        if best_diff is None or diff < best_diff:
            best_diff, best = diff, per
    # The same periods give a start-point-only wind field (time, no space), so a
    # changing wind is still accounted for when Open-Meteo is unavailable.
    hourly = {"time": [], "wind_speed_10m": [], "wind_direction_10m": []}
    for per in periods:
        hourly["time"].append(str(per["startTime"])[:16])
        hourly["wind_speed_10m"].append(_parse_mph(per.get("windSpeed")))
        hourly["wind_direction_10m"].append(_compass_to_deg(per.get("windDirection")))
    return Wind(
        direction_from_deg=_compass_to_deg(best.get("windDirection")),
        speed_mph=_parse_mph(best.get("windSpeed")),
        gust_mph=_parse_mph(best.get("windGust")),
        valid_time=str(best.get("startTime", ""))[:16],   # 'YYYY-MM-DDTHH:MM'
        field=_field_from_hourlies([(lat, lng)], [hourly], when),
    )


def _compass_to_deg(label) -> float:
    """A 16-point compass label ('SSW') -> degrees the wind comes FROM (0=N)."""
    if not label:
        return 0.0
    try:
        return COMPASS_16.index(str(label).strip().upper()) * 22.5
    except ValueError:
        return 0.0


def _parse_mph(text) -> float:
    """Pull a speed out of an NWS string like '10 mph' or '5 to 10 mph' (-> 10)."""
    if not text:
        return 0.0
    nums = re.findall(r"\d+(?:\.\d+)?", str(text))
    return max(float(n) for n in nums) if nums else 0.0


def get_wind_historical(lat: float, lng: float, when: dt.datetime) -> Wind:
    """Wind that actually blew at the hour nearest `when` (a past ride time).

    `get_wind` only covers the 7-day forecast, so backfilling the wind for a
    recorded trip needs the Open-Meteo archive. The archive lags real time by a
    few days, so for very recent dates we fall back to the forecast endpoint's
    `past_days` window (which reaches back up to ~92 days). `when` is naive local.
    """
    if when.tzinfo is not None:
        # RWGPS timestamps carry the ride's local offset; drop it to a naive
        # local wall-clock time, which is what Open-Meteo (timezone=auto) returns
        # and what _nearest_time_index compares against. Mixing the two raises
        # "can't subtract offset-naive and offset-aware datetimes".
        when = when.replace(tzinfo=None)
    days_ago = (dt.datetime.now() - when).days
    if days_ago <= 7:
        return _wind_from_forecast_past(lat, lng, when, past_days=min(92, days_ago + 2))
    return _wind_from_archive(lat, lng, when)


def _wind_from_archive(lat: float, lng: float, when: dt.datetime) -> Wind:
    day = when.strftime("%Y-%m-%d")
    r = requests.get(
        ARCHIVE_URL,
        params={
            "latitude": lat,
            "longitude": lng,
            "start_date": day,
            "end_date": day,
            "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
            "wind_speed_unit": "mph",
            "timezone": "auto",
        },
        timeout=30,
    )
    r.raise_for_status()
    h = r.json().get("hourly") or {}
    if not h.get("time"):
        # Archive has no data yet for this (recent) date — fall back to forecast.
        return _wind_from_forecast_past(lat, lng, when, past_days=92)
    return _wind_from_hourly(h, when)


def _wind_from_forecast_past(lat: float, lng: float, when: dt.datetime,
                             past_days: int) -> Wind:
    r = requests.get(
        FORECAST_URL,
        params={
            "latitude": lat,
            "longitude": lng,
            "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
            "wind_speed_unit": "mph",
            "timezone": "auto",
            "past_days": max(1, past_days),
            "forecast_days": 1,
        },
        timeout=30,
    )
    r.raise_for_status()
    return _wind_from_hourly(r.json()["hourly"], when)


def _wind_from_hourly(h: dict, when: dt.datetime) -> Wind:
    """Build a Wind from an Open-Meteo `hourly` block at the hour nearest `when`."""
    idx = _nearest_time_index(h["time"], when)
    gusts = h.get("wind_gusts_10m") or []
    gust = gusts[idx] if idx < len(gusts) and gusts[idx] is not None else 0.0
    return Wind(
        direction_from_deg=float(h["wind_direction_10m"][idx]),
        speed_mph=float(h["wind_speed_10m"][idx]),
        gust_mph=float(gust),
        valid_time=h["time"][idx],
    )


def _nearest_time_index(times, when: dt.datetime) -> int:
    target = when.replace(minute=0, second=0, microsecond=0)
    best_diff, best_i = None, 0
    for i, t in enumerate(times):
        ti = dt.datetime.fromisoformat(t)
        diff = abs((ti - target).total_seconds())
        if best_diff is None or diff < best_diff:
            best_diff, best_i = diff, i
    return best_i


def hourly_forecast(lat: float, lng: float, start: dt.datetime, hours: int = 6) -> list:
    """Hourly wind at one point from the hour of `start` (naive local time) for
    `hours` hours: [{time, speed_mph, gust_mph, from_deg}], from the shared
    Open-Meteo cache. [] when the forecast can't be fetched or doesn't reach."""
    try:
        h = _open_meteo_hourlies([(lat, lng)])[0]
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return []
    i = _nearest_time_index(h["time"], start)
    gusts = h.get("wind_gusts_10m") or []
    out = []
    for k in range(i, min(i + max(1, hours) + 1, len(h["time"]))):
        out.append({"time": h["time"][k],
                    "speed_mph": round(float(h["wind_speed_10m"][k]), 1),
                    "gust_mph": round(float(gusts[k] or 0.0), 1) if k < len(gusts) else 0.0,
                    "from_deg": round(float(h["wind_direction_10m"][k]))})
    return out


GUST_WARN_MPH = 30.0          # gusts at or above this over the ride: say so
SUSTAINED_WARN_MPH = 20.0     # the owner's outdoor line: sustained wind under ~20 mph


def wind_warnings(rows) -> list:
    """Warnings for an hourly series (`hourly_forecast` rows) covering a ride:
    ['gusts to 36 mph (at 2026-12-22T15:00): consider riding indoors', ...]."""
    if not rows:
        return []
    out = []
    peak = max(rows, key=lambda r: r["gust_mph"])
    if peak["gust_mph"] >= GUST_WARN_MPH:
        out.append(f"gusts to {peak['gust_mph']:.0f} mph (at {peak['time']}): "
                   f"consider riding indoors")
    top = max(rows, key=lambda r: r["speed_mph"])
    if top["speed_mph"] >= SUSTAINED_WARN_MPH:
        out.append(f"sustained wind up to {top['speed_mph']:.0f} mph (at {top['time']}): "
                   f"above the ~{SUSTAINED_WARN_MPH:.0f} mph outdoor line")
    return out

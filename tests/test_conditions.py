"""Offline tests for riding conditions and best start times (conditions.py and the
get_conditions tool). The forecast is hand-made; the clock is pinned."""
import datetime as dt
import json

import pytest

from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from windroute import conditions as cond

DAY0 = dt.datetime(2026, 12, 21)                      # "yesterday"


def _data(days=10, **change):
    """An Open-Meteo answer: mild, dry, 8 mph SW all week. `change`: name -> {hours after
    DAY0: value}."""
    n = days * 24
    base = {"temperature_2m": 50.0, "apparent_temperature": 48.0,
            "precipitation_probability": 0, "precipitation": 0.0, "wind_speed_10m": 8.0,
            "wind_gusts_10m": 14.0, "wind_direction_10m": 225}
    h = {"time": [f"{DAY0 + dt.timedelta(hours=k):%Y-%m-%dT%H:%M}" for k in range(n)]}
    for k, v in base.items():
        h[k] = [change.get(k, {}).get(i, v) for i in range(n)]
    dates = [(DAY0 + dt.timedelta(days=k)).date() for k in range(days)]
    return {"utc_offset_seconds": -21600, "hourly": h,
            "daily": {"time": [str(d) for d in dates],
                      "sunrise": [f"{d}T07:15" for d in dates],
                      "sunset": [f"{d}T16:30" for d in dates]}}


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(cond.Forecast, "now", lambda self: dt.datetime(2026, 12, 22, 6, 0))


def _at(day, hour, minute=0):
    return DAY0 + dt.timedelta(days=day, hours=hour, minutes=minute)


def _problems(fc, day=1, hour=10, mins=120, lim=None):
    start = _at(day, hour)
    return cond.problems(fc, start, start + dt.timedelta(minutes=mins), lim or cond.Limits())


def test_a_mild_day_has_no_warnings():
    assert _problems(cond.parse(_data())) == {}


@pytest.mark.parametrize("name, value, below, kind", [
    ("wind_gusts_10m", 30.0, 29.9, "gusts"), ("wind_speed_10m", 20.0, 19.9, "wind"),
    ("apparent_temperature", 34.0, 35.0, "cold"),
    ("precipitation_probability", 50, 49, "rain")])
def test_each_limit_and_its_edge(name, value, below, kind):
    assert set(_problems(cond.parse(_data(**{name: {35: value}})))) == {kind}   # 11 AM
    assert _problems(cond.parse(_data(**{name: {35: below}}))) == {}
    assert _problems(cond.parse(_data(**{name: {40: value}}))) == {}            # after it


def test_limits_can_be_changed():
    fc = cond.parse(_data(wind_gusts_10m={35: 26.0}))
    assert set(_problems(fc, lim=cond.Limits(gust_mph=25))) == {"gusts"}


def test_ice_needs_wet_then_freezing():
    cold = {k: 30.0 for k in range(24, 48)}
    last_night = {22: 0.05}                             # 10 PM the evening before
    assert "ice" in _problems(cond.parse(_data(temperature_2m=cold, precipitation=last_night)))
    assert "ice" not in _problems(cond.parse(_data(temperature_2m=cold)))
    assert "ice" not in _problems(cond.parse(_data(precipitation=last_night)))
    long_ago = {8: 0.05}
    assert "ice" not in _problems(cond.parse(_data(temperature_2m=cold, precipitation=long_ago)))


def test_finishing_after_sunset():
    fc = cond.parse(_data())
    assert "sunset (4:30 PM)" in _problems(fc, hour=15)["dark"]
    assert _problems(fc, hour=14) == {}
    assert "sunrise" in _problems(fc, hour=6)["dark"]


def test_best_starts_avoid_the_bad_hours_and_say_why():
    # today: 25 mph all day. tomorrow: rain in the morning, fine from noon.
    fc = cond.parse(_data(wind_speed_10m={k: 25.0 for k in range(24, 48)},
                          precipitation_probability={k: 90 for k in range(48, 60)}))
    out = cond.best_windows(fc, 120, _at(1, 0), _at(2, 23))
    top = out[0]
    assert top["start"] == _at(2, 12) and top["problems"] == {}
    assert top["reason"] == ("dry, feels 48 F, 8 mph SW wind (gusts 14), back 2:30 before "
                             "sunset")
    assert [w["score"] for w in out] == sorted((w["score"] for w in out), reverse=True)
    starts = sorted(w["start"] for w in out)
    assert all((b - a).total_seconds() >= 3 * 3600 for a, b in zip(starts, starts[1:]))
    assert all(w["start"] >= dt.datetime(2026, 12, 22, 6) for w in out)      # none past


def test_a_ride_past_the_forecast_is_left_out():
    fc = cond.parse(_data(days=2))
    assert cond.best_windows(fc, 120, _at(1, 0), _at(5, 0))[-1]["end"] <= _at(2, 0)
    assert cond.best_windows(fc, 120, _at(3, 0), _at(5, 0)) == []


def test_the_read_covers_yesterday_and_a_week_and_is_cached(monkeypatch):
    calls = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return _data()
    monkeypatch.setattr(cond.requests, "get",
                        lambda url, params, timeout: calls.append(params) or Resp())
    monkeypatch.setattr(cond, "_cache", {})
    cond.get_forecast(40.1, -88.2)
    cond.get_forecast(40.1, -88.2)
    assert len(calls) == 1
    assert calls[0]["past_days"] == 1 and calls[0]["forecast_days"] >= 8


def test_tool(monkeypatch):
    monkeypatch.setattr(cond, "get_forecast", lambda lat, lng: cond.parse(
        _data(wind_gusts_10m={34: 36.0})))
    args = {"start": "CBC", "start_time": "2026-12-22T10:00"}
    _, a, b, c = _run([INIT, _call("get_conditions", {**args, "hours": 4}),
                       _call("get_conditions", {**args, "ride_min": 120,
                                                "until": "2026-12-28"}, 3),
                       _call("get_conditions", {**args, "ride_min": 120,
                                                "until": "2026-12-30"}, 4)])
    plain, best = _result(a), _result(b)
    assert len(plain["hourly"]) == 4 and "best_starts" not in plain
    assert plain["warnings"] == ["gusts to 36 mph"]
    assert plain["hourly"][0] == {
        "time": "2026-12-22T10:00", "temp_f": 50, "feels_f": 48, "precip_pct": 0,
        "precip_in": 0.0, "wind_mph": 8, "gust_mph": 36, "from": "SW"}
    assert plain["sun"] == {"2026-12-22": {"sunrise": "07:15", "sunset": "16:30"}}
    assert [s["rank"] for s in best["best_starts"]] == [1, 2, 3, 4, 5]
    assert best["best_starts"][0]["reason"] and len(json.dumps(best)) < 6000
    assert _result(c)["status"] == "error"


def test_tool_says_when_the_forecast_is_down(monkeypatch):
    def down(*a):
        raise cond.requests.Timeout("slow")
    monkeypatch.setattr(cond, "get_forecast", down)
    _, r = _run([INIT, _call("get_conditions", {"start": "CBC",
                                                "start_time": "2026-12-22T10:00"})])
    assert "Try again" in _result(r)["error"]


# --------------------------------------------------------------------------- #
# Dec 22 live test: rain amount, and only good daylight starts
# --------------------------------------------------------------------------- #
def test_a_wet_ride_warns_whatever_the_chance_and_says_how_much():
    wet = _data(precipitation_probability={k: 43 for k in range(32, 34)},
                precipitation={32: 0.14, 33: 0.10})                   # 8-10 AM today
    fc = cond.parse(wet)
    assert _problems(fc, hour=8)["rain"] == "43% chance of rain or snow, 0.24 in"
    drizzle = cond.parse(_data(precipitation={32: 0.02, 33: 0.02}))
    assert "rain" not in _problems(drizzle, hour=8)
    top = cond.best_windows(fc, 120, _at(1, 8), _at(1, 8), cond.Limits())
    assert top[0]["precip_in"] == 0.24 and "43% chance of rain, 0.24 in" in top[0]["reason"]
    # the amount counts: same chance, less rain, better score
    less = cond.parse(_data(precipitation_probability={k: 43 for k in range(32, 34)}))
    assert cond.best_windows(less, 120, _at(1, 8), _at(1, 8))[0]["score"] > top[0]["score"] + 40


def test_no_start_in_the_dark_unless_asked():
    fc = cond.parse(_data())
    out = cond.best_windows(fc, 120, _at(1, 0), _at(3, 23))
    assert out and all(dt.time(7, 15) <= w["start"].time() <= dt.time(14, 30) for w in out)
    night = cond.best_windows(fc, 120, _at(2, 18), _at(2, 23), allow_dark=True)
    assert night and "dark" in night[0]["problems"] and night[0]["score"] > 0
    assert cond.best_windows(fc, 120, _at(2, 18), _at(2, 23)) == []
    assert "daylight" in cond.why_none(fc, 120, _at(2, 18), _at(2, 23))


def test_bad_days_give_fewer_starts_and_none_gives_a_reason():
    storm = {k: 45.0 for k in range(24, 72)}
    bad = dict(wind_gusts_10m=storm, wind_speed_10m={k: 28.0 for k in range(24, 72)},
               precipitation={k: 0.1 for k in range(24, 72)})
    fc = cond.parse(_data(**bad))
    assert cond.best_windows(fc, 120, _at(1, 0), _at(2, 23)) == []
    why = cond.why_none(fc, 120, _at(1, 0), _at(2, 23))
    assert "gusts to 45 mph" in why and "\n" not in why
    some = cond.best_windows(fc, 120, _at(1, 0), _at(3, 23))        # one good day after
    assert 0 < len(some) < 5 and all(w["start"].date() == _at(3, 0).date() for w in some)
    assert all(w["score"] > 0 for w in some)


def test_the_tool_returns_an_empty_list_with_a_note(monkeypatch):
    monkeypatch.setattr(cond, "get_forecast", lambda lat, lng: cond.parse(_data()))
    args = {"start": "CBC", "start_time": "2026-12-22T18:00", "ride_min": 120}
    _, a, b = _run([INIT, _call("get_conditions", args),
                    _call("get_conditions", {**args, "allow_dark": True}, 3)])
    a, b = _result(a), _result(b)
    assert a["best_starts"] == [] and "allow_dark" in a["note"]
    assert b["best_starts"][0]["precip_in"] == 0 and "note" not in b

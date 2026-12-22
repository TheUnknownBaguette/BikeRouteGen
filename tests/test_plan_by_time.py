"""Offline tests for planning by ride time (`duration_min`)."""
import pytest

from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import NORTH_WIND, START, TEMPO_2X12, _out_back, _plan, _stub_planner
import webapp
from windroute import planner


def _sized(monkeypatch, stretch=1.15):
    """A router whose routes come back `stretch` times longer than asked. Records the
    (target, shapes, n) of every call."""
    calls = []

    def gen(lat=None, lng=None, target_km=None, ride_type=None, api_key=None, n=8, **kw):
        calls.append((target_km, tuple(kw["shapes"]), n))
        out = []
        for k in range(n):
            c = _out_back(target_km * stretch / 2 * (1 + 0.004 * k))
            c.shape = kw["shapes"][k % len(kw["shapes"])]
            out.append(c)
        return out
    monkeypatch.setattr(planner.engine, "geocode", lambda loc, near=None: (*START, "CBC"))
    monkeypatch.setattr(planner.engine, "get_wind", lambda *a, **k: NORTH_WIND)
    monkeypatch.setattr(planner.engine, "generate_candidates", gen)
    return calls


def _timed(minutes, **kw):
    return planner.plan_routes("40.1,-88.2", start="2026-12-19 09:00", fast_roads=False,
                               service_roads=False, wind_exposure=False, corrections=False,
                               duration_min=minutes, **kw)


def test_routes_are_resized_until_the_time_is_right(monkeypatch):
    calls = _sized(monkeypatch)
    res = _timed(120)
    top = res.options[0].candidate
    assert abs(top.time_error) <= 0.05
    assert top.ride_hours * 60 == pytest.approx(120, rel=0.05)
    assert res.duration_min == 120 and res.distance == pytest.approx(34.0)
    assert calls[0][0] == pytest.approx(34 * 1.609344)          # 2 h at 17 mph
    assert 1 < len(calls) <= 1 + planner.TIME_RETRIES           # a small, capped retry
    assert all(n == 1 and t < calls[0][0] for t, _, n in calls[1:])


def test_no_extra_routing_when_the_first_routes_are_on_time(monkeypatch):
    calls = _sized(monkeypatch, stretch=1.0)
    assert abs(_timed(120).options[0].candidate.time_error) <= 0.05
    assert len(calls) == 1


def test_a_time_nothing_reaches_is_said(monkeypatch):
    _stub_planner(monkeypatch)                                  # fixed 20-60 km routes
    res = _timed(500)
    assert any(n.startswith("time: no route came within 5%") for n in res.notes)


def test_time_and_workout_together(monkeypatch):
    _sized(monkeypatch)
    res = _timed(150, workout=TEMPO_2X12)
    top = res.options[0].candidate
    assert top.workout_fit.fits and abs(top.time_error) <= 0.05


def test_exactly_one_of_distance_and_time(monkeypatch):
    _sized(monkeypatch)
    for kw in ({}, {"distance": 20, "duration_min": 60}):
        with pytest.raises(ValueError, match="either a distance or a ride time"):
            planner.plan_routes("40.1,-88.2", **kw)


def test_plans_by_distance_are_untouched(monkeypatch):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(planner, "_rank_by_time", lambda *a: pytest.fail("not by time"))
    monkeypatch.setattr(planner, "_retime_candidates", lambda *a: pytest.fail("not by time"))
    res = _plan()
    assert all(c.time_error is None for c in res.ranked) and res.distance == 36


def test_tool_reports_the_time_error(monkeypatch, tmp_path):
    _sized(monkeypatch)
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    args = {"start": "CBC", "start_time": "2026-12-19T09:00"}
    _, a, b, c = _run([INIT, _call("plan_route", {**args, "duration_min": 120}),
                       _call("plan_route", args, 3),
                       _call("plan_route", {**args, "duration_min": 60, "distance": 20}, 4)])
    top = _result(a)["options"][0]
    assert abs(top["time_error_pct"]) <= 5 and abs(top["est_min"] - 120) <= 6
    assert top["time_error_min"] == top["est_min"] - 120
    assert "exactly one" in _result(b)["error"] and "exactly one" in _result(c)["error"]

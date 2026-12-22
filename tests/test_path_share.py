"""Offline tests for how much of a road ride may be on paths (`max_path_pct`)."""
import pytest

from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import START, _out_back, _plan, _stub_planner
import webapp
from windroute import planner, scoring
from windroute.routing import LESS_PATH_PROFILE


def _route(km, path=0.0, busy=0.0, run=0.1):
    c = _out_back(km)
    c.path_frac, c.poor_road_frac, c.path_run_frac = path, busy, run
    return c


def _router(monkeypatch, usual, off_path):
    """The usual profile returns `usual`, the road profile `off_path`; counts the calls."""
    _stub_planner(monkeypatch)
    calls = []

    def gen(*a, profile=None, **k):
        calls.append(profile)
        out = [_route(*r) for r in (off_path if profile else usual)]
        for c in out:
            c.profile = profile or ""
        return out
    monkeypatch.setattr(planner.engine, "generate_candidates", gen)
    return calls


PATHY = [(29.0, .39), (28.5, .37), (28.0, .26)]          # the live test's three options


def test_a_pathy_road_ride_gets_road_routes_too_and_they_win(monkeypatch):
    calls = _router(monkeypatch, PATHY, [(28.0, .05), (27.0, .12)])
    res = _plan()
    assert calls == [None, LESS_PATH_PROFILE]
    assert res.options[0].candidate.path_frac < 0.15
    assert not any(n.startswith("paths:") for n in res.notes)


def test_paths_are_not_traded_for_busy_roads(monkeypatch):
    _router(monkeypatch, PATHY, [(28.0, .05, .40), (27.0, .0, .45)])
    res = _plan()
    assert res.options[0].candidate.path_frac > 0.15
    assert any("paths:" in n and "busier roads (40% busy against 0%)" in n for n in res.notes)
    res = _plan(max_path_pct=5)                          # not even when asked for
    assert res.options[0].candidate.path_frac > 0.15


def test_no_extra_calls_when_the_usual_routes_are_fine(monkeypatch):
    calls = _router(monkeypatch, [(29.0, .1), (28.5, .0), (28.0, .14)], [])
    assert _plan().options and calls == [None]


def test_the_limit_can_be_set_and_only_road_rides_have_one_by_default(monkeypatch):
    calls = _router(monkeypatch, PATHY, [(28.0, .05), (27.0, .12)])
    _plan(ride_type="gravel"), _plan(ride_type="mixed"), _plan(max_path_pct=50)
    assert calls == [None] * 3
    assert _plan(max_path_pct=8, ride_type="gravel").options[0].candidate.path_frac == .05
    with pytest.raises(ValueError, match="max_path_pct"):
        _plan(max_path_pct=130)


def test_the_share_costs_less_than_the_same_length_of_busy_road():
    assert scoring.W_PATH_SHARE < min(scoring.W_POOR, scoring.W_FAST, scoring.W_BUSY)
    assert scoring.weights_for(None, "road").w_path_share == scoring.W_PATH_SHARE
    assert scoring.weights_for(None, "gravel").w_path_share == 0
    assert scoring.weights_for(None, "mixed").w_path_share == 0


def test_options_report_path_pct(monkeypatch, tmp_path):
    _router(monkeypatch, PATHY, [(28.0, .05), (27.0, .12)])
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    _, a = _run([INIT, _call("plan_route", {"start": f"{START[0]},{START[1]}", "distance": 36,
                                            "start_time": "2026-12-19T09:00",
                                            "max_path_pct": 10})])
    assert _result(a)["options"][0]["path_pct"] == 5


def _shares(res):
    return [round(o.candidate.path_frac, 2) for o in res.options]


def test_the_riders_limit_holds_for_every_option(monkeypatch):
    # the second live test: a 13% pick, with 39% and 26% as its alternatives
    _router(monkeypatch, [(29.0, .13), (25.0, .39), (22.0, .26)], [])
    res = _plan(max_path_pct=15)
    assert _shares(res) == [.13]
    assert any(n.startswith("paths: fewer options than usual") for n in res.notes)
    _router(monkeypatch, [(29.0, .13), (25.0, .39), (22.0, .26)], [(24.0, .08), (21.0, .04)])
    assert max(_shares(_plan(max_path_pct=15))) <= .15


def test_without_a_limit_from_the_rider_a_little_over_is_kept_and_explained(monkeypatch):
    _router(monkeypatch, [(29.0, .13), (25.0, .39), (22.0, .26)], [])
    res = _plan()
    assert _shares(res) == [.13, .26]
    assert "26% on paths, over the usual 15%" in res.options[1].candidate.path_why
    assert not res.options[0].candidate.path_why


def test_when_nothing_keeps_to_the_limit_the_least_path_is_offered(monkeypatch):
    _router(monkeypatch, [(29.0, .39), (25.0, .37), (22.0, .26)], [])
    res = _plan(max_path_pct=15)
    assert _shares(res) == [.26]
    assert "no route found from here keeps under 15%" in res.options[0].candidate.path_why


def test_the_tool_flags_an_option_over_the_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    _router(monkeypatch, [(29.0, .13), (22.0, .26)], [])
    args = {"start": f"{START[0]},{START[1]}", "distance": 36,
            "start_time": "2026-12-19T09:00"}
    _, a, b = _run([INIT, _call("plan_route", args),
                    _call("plan_route", {**args, "max_path_pct": 5}, 3)])
    top, other = _result(a)["options"]
    assert "over_path_limit" not in top
    assert other["over_path_limit"] is True and "26%" in other["path_note"]
    (only,) = _result(b)["options"]
    assert only["over_path_limit"] is True and "no route found" in only["path_note"]

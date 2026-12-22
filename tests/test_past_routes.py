"""Offline tests for route memory: past sent routes and `avoid_recent`."""
import pytest

import mcp_server
import webapp
from tests import fake_store
from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import START, TEMPO_2X12, _out_back, _plan, _stub_planner
from windroute import planner, recent

ARGS = {"start": "CBC", "start_time": "2026-12-19T09:00", "distance": 24}


@pytest.fixture
def sender(monkeypatch, tmp_path):
    """A store and a Ride with GPS that hands out routes/101, /102, ..."""
    fake = fake_store.install(monkeypatch)
    _stub_planner(monkeypatch)
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(webapp, "_rl_hits", type(webapp._rl_hits)(list))
    monkeypatch.setattr(webapp, "_rwgps_config", lambda: ("k", "t", ""))
    ids = iter(range(101, 200))
    monkeypatch.setattr(webapp, "send_to_rwgps", lambda *a, **k: {
        "url": f"https://ridewithgps.com/routes/{next(ids)}"})
    return fake


def _send(option=0):
    _, p = _run([INIT, _call("plan_route", ARGS)])
    pid = _result(p)["plan_id"]
    _run([INIT, _call("send_to_rwgps", {"plan_id": pid, "option": option})])
    return _result(p)["options"][option]


def test_share_ignores_the_start_and_sparse_points():
    c = _out_back(12.0)
    assert recent.share(c.coords, recent.cells([c.coords])) == pytest.approx(1.0)
    # the same road drawn with only its ends, ridden half way
    half = [c.coords[0], c.coords[len(c.coords) // 4]]
    got = recent.share(c.coords, recent.cells([half]))
    assert 0.3 < got < 0.4                                   # km 3-6 of km 3-12
    aside = [(la, lo + 0.002) for la, lo in c.coords]        # a street 170 m over
    assert recent.share(c.coords, recent.cells([aside])) == 0.0
    near = [c.coords[0], c.coords[2]]
    assert recent.share(c.coords, recent.cells([near])) == 0.0


def test_wind_still_beats_fresh_roads():
    a, b = _out_back(12.0), _out_back(12.0)
    b.coords = [(la, lo + 0.01) for la, lo in b.coords]
    ridden = recent.cells([a.coords])
    a.total_score, b.total_score = 1.0, 0.95                 # a similar wind line
    assert planner._rank_by_recent([a, b], ridden)[0] is b
    a.total_score, b.total_score = 1.2, 1.0                  # a clearly better one
    assert planner._rank_by_recent([a, b], ridden)[0] is a


def test_plans_that_dont_ask_are_unchanged(monkeypatch):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(planner, "_rank_by_recent", lambda *a: pytest.fail("not asked"))
    assert all(c.recent_frac is None for c in _plan().ranked)


def test_sent_routes_are_listed_and_replanned(sender):
    first, second = _send(0), _send(1)
    _, r, fit, none = _run([
        INIT, _call("list_past_routes", {}),
        _call("fit_workout_to_route", {"past_route": 101, "start_time": "2026-12-26T10:00",
                                       "workout": TEMPO_2X12}, 3),
        _call("fit_workout_to_route", {"past_route": 9, "start_time": "2026-12-26T10:00"}, 4)])
    rows = _result(r)["routes"]
    assert [x["id"] for x in rows] == [102, 101]
    assert rows[1]["distance_mi"] == first["distance_mi"]
    assert rows[0]["distance_mi"] == second["distance_mi"]
    assert rows[1]["planned_for"].startswith("2026-12-19") and "coords" not in str(rows)
    fit = _result(fit)
    assert fit["status"] == "done" and fit["options"][0]["distance_mi"] == first["distance_mi"]
    assert "routes/101" in fit["options"][0]["intervals_workout"]       # its own link
    assert "No such past route" in _result(none)["error"]


def test_avoid_recent(sender):
    _send(0)
    _, a, b = _run([INIT, _call("plan_route", {**ARGS, "avoid_recent": 3}),
                    _call("plan_route", ARGS, 3)])
    a, b = _result(a), _result(b)
    assert any("last 1 sent route" in n and "routes" not in n for n in a["notes"])
    assert all(0 <= o["recent_roads_pct"] <= 100 for o in a["options"])
    assert max(o["recent_roads_pct"] for o in a["options"]) > 50
    assert "recent_roads_pct" not in b["options"][0]


def test_nothing_sent_or_no_store_is_said(sender, monkeypatch):
    _, a, l = _run([INIT, _call("plan_route", {**ARGS, "avoid_recent": 3}),
                    _call("list_past_routes", {}, 3)])
    assert any("no sent routes on file" in n for n in _result(a)["notes"])
    assert _result(l) == {"routes": []}
    sender.fail = 401
    _, l = _run([INIT, _call("list_past_routes", {})])
    assert "Couldn't reach the storage" in _result(l)["error"]
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN")
    _, l = _run([INIT, _call("list_past_routes", {})])
    assert "no storage" in _result(l)["error"]

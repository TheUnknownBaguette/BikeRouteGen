"""Offline tests for the optional cafe stop (cafes.py, `cafe_stop`)."""
import pytest

from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import NORTH_WIND, START, TEMPO_2X12, _out_back, _plan, _stub_planner
import webapp
from windroute import cafes, planner, routing
from windroute.geometry import _destination

TOWN = _destination(*START, 0.0, 14.0)          # 14 km up the out-and-back road


def _cafe(east_m=0, at=TOWN, name="Philo Coffee", hours=""):
    p = _destination(*at, 90, east_m / 1000) if east_m else at
    return cafes.Cafe(name, p[0], p[1], hours)


def _leg_through(calls):
    """A router that goes straight a -> cafe -> b."""
    def go(key, profile, pts, timeout, keep_spurs=False):
        assert keep_spurs                # in and back out the same way is allowed here
        calls.append(pts)
        coords = [(la, lo) for lo, la in pts]
        d = sum(cafes._haversine_km(a, b) for a, b in zip(coords, coords[1:]))
        return routing.OrsLeg(coords, [200.0] * 3, d, 1.0, 0.0, 0.0, 0.0, 0.0,
                              ["Main St", "Main St", "end"], 0.0)
    return go


def _ask(**kw):
    return cafes.parse_ask(kw)


def test_ask_is_checked():
    assert cafes.parse_ask(None) is None
    a = _ask(near_mi=20)
    assert a.after_last_effort and a.near_km == pytest.approx(32.19, abs=.01)
    for bad in ({"near": 3}, {"near_mi": -1}, "yes"):
        with pytest.raises(ValueError):
            cafes.parse_ask(bad)


def test_the_stop_is_near_the_mile_asked_for_and_never_beside_the_start():
    c = _out_back(20.0)                                  # 40 km there and back
    near_start = _cafe(at=_destination(*START, 0.0, 1.0), name="Home")
    early = _cafe(at=_destination(*START, 0.0, 6.0), name="Early")
    both = [near_start, early, _cafe()]
    assert cafes.best_stop(c, both, _ask(near_mi=4)).cafe.name == "Early"
    s = cafes.best_stop(c, both, _ask(near_mi=16))       # the way back through town
    assert s.cafe.name == "Philo Coffee" and s.on_route and s.km == pytest.approx(26, abs=.2)
    assert cafes.best_stop(c, [near_start], _ask()) is None
    assert cafes.best_stop(c, [_cafe(east_m=3000)], _ask()) is None


def test_after_the_last_effort():
    from windroute import workout
    c = _out_back(20.0)
    c.workout_fit = workout.fit_workout(c, NORTH_WIND, workout.parse_workout(TEMPO_2X12), 17)
    end = max(p.end_km for p in c.workout_fit.placements)
    s = cafes.best_stop(c, [_cafe(at=_destination(*START, 0.0, 4.0))], _ask(near_mi=2))
    assert s.km > end                                    # the pass on the way home
    assert cafes.best_stop(c, [_cafe(at=_destination(*START, 0.0, 4.0))],
                           _ask(near_mi=2, after_last_effort=False)).km < 5


def test_detour_goes_to_the_door_and_keeps_the_rest(monkeypatch):
    calls = []
    monkeypatch.setattr(routing, "_ors_directions", _leg_through(calls))
    c = _out_back(20.0)
    c.eles = [200.0] * len(c.coords)
    stop = cafes.best_stop(c, [_cafe(east_m=600)], _ask(near_mi=16))
    assert not stop.on_route and stop.off_km == pytest.approx(0.6, abs=.02)
    new, at = cafes.detour(c, stop, _ask(near_mi=16), "k", "road")
    assert len(calls) == 1 and at.on_route and 0 < at.detour_km < 1.5
    assert new.distance_km == pytest.approx(c.distance_km + at.detour_km)
    assert new.distance_km == pytest.approx(cafes._cum(new.coords)[-1], rel=.01)
    assert len(new.coords) == len(new.road_names) == len(new.eles)
    k = new.coords.index(calls[0][0][::-1] and tuple(calls[0][0][::-1]))
    assert new.coords[:k] == c.coords[:k] and new.coords[-1] == c.coords[-1]
    assert new.paved_frac == pytest.approx(1.0) and c.cafe is None


def test_a_long_detour_is_refused(monkeypatch):
    def far(*a, **k):
        return routing.OrsLeg([START, TOWN], [], 30.0, 1, 0, 0, 0, 0, ["a", "b"], 0)
    monkeypatch.setattr(routing, "_ors_directions", far)
    c = _out_back(20.0)
    stop = cafes.best_stop(c, [_cafe(east_m=600)], _ask(near_mi=16))
    assert cafes.detour(c, stop, _ask(), "k", "road") is None


def _planned(monkeypatch, found, **kw):
    _stub_planner(monkeypatch)

    def near(*a, **k):
        if isinstance(found, Exception):
            raise found
        return found
    monkeypatch.setattr(cafes, "cafes_near", near)
    return _plan(**kw)


def test_plan_routes_past_the_cafe_after_the_workout(monkeypatch):
    calls = []
    monkeypatch.setattr(routing, "_ors_directions", _leg_through(calls))
    res = _planned(monkeypatch, [_cafe(east_m=500, hours="Mo-Fr 07:00-15:00")],
                   workout=TEMPO_2X12, cafe_stop={"near_mi": 16})
    top = res.options[0].candidate
    assert top.cafe.on_route and top.cafe.cafe.hours and top.cafe.hours_in > 0.5
    assert top.workout_fit.fits
    assert top.cafe.km > max(p.end_km for p in top.workout_fit.placements)
    assert 1 <= len(calls) <= 3                         # one per shown option at most
    assert any(c is top for c in res.ranked)


def test_no_cafe_and_no_answer_are_different_notes(monkeypatch):
    res = _planned(monkeypatch, [], cafe_stop={})
    assert any(n == "cafe: none mapped on or near these routes" for n in res.notes)
    res = _planned(monkeypatch, RuntimeError("down"), cafe_stop={})
    assert any("couldn't look up cafes" in n for n in res.notes)
    assert res.options and res.options[0].candidate.cafe is None


def test_a_refused_detour_keeps_the_route_and_says_how_far_off(monkeypatch):
    def limited(*a, **k):
        raise RuntimeError("rate limit")
    monkeypatch.setattr(routing, "_ors_directions", limited)
    res = _planned(monkeypatch, [_cafe(east_m=500)], cafe_stop={"near_mi": 16})
    assert not res.options[0].candidate.cafe.on_route


def test_plans_without_a_stop_never_look(monkeypatch):
    monkeypatch.setattr(cafes, "cafes_near", lambda *a, **k: pytest.fail("not asked for"))
    _stub_planner(monkeypatch)
    assert all(c.cafe is None for c in _plan().ranked)


def test_lookup_reads_nodes_and_buildings_once(monkeypatch):
    calls = []
    monkeypatch.setattr(cafes, "_cache", {})
    monkeypatch.setattr(cafes.surface, "overpass_json", lambda q, *a, **k: calls.append(q) or [
        {"type": "node", "lat": 40.0, "lon": -88.1,
         "tags": {"name": "A", "opening_hours": "24/7"}},
        {"type": "way", "center": {"lat": 40.1, "lon": -88.2}, "tags": {"name": "B"}},
        {"type": "node", "lat": 40.2, "lon": -88.2, "tags": {}}])
    got = cafes.cafes_near(40.1, -88.2, 30)
    cafes.cafes_near(40.1, -88.2, 30)
    assert [(c.name, c.hours) for c in got] == [("A", "24/7"), ("B", "")] and len(calls) == 1


def test_tool_output(monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(cafes, "cafes_near", lambda *a, **k: [_cafe()])
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    args = {"start": "CBC", "start_time": "2026-12-19T09:00", "distance": 24}
    _, a, b = _run([INIT, _call("plan_route", {**args, "cafe_stop": {"near_mi": 16}}),
                    _call("plan_route", args, 3)])
    cafe = _result(a)["options"][0]["cafe"]
    assert cafe["name"] == "Philo Coffee" and cafe["opening_hours"] == "unknown"
    assert cafe["on_route"] and cafe["off_route_m"] == 0 and cafe["distance_mi"] > 8
    assert "09:20" < cafe["arrive_about"] < "12:00"
    assert "cafe" not in _result(b)["options"][0]


def test_a_detour_that_gets_no_nearer_is_refused(monkeypatch):
    def nowhere(key, profile, pts, timeout, keep_spurs):
        a, b = (pts[0][1], pts[0][0]), (pts[2][1], pts[2][0])
        return routing.OrsLeg([a, TOWN, b], [], 1.7, 1, 0, 0, 0, 0, ["a", "a", "b"], 0)
    monkeypatch.setattr(routing, "_ors_directions", nowhere)
    c = _out_back(20.0)
    stop = cafes.best_stop(c, [_cafe(east_m=900)], _ask(near_mi=16))
    assert cafes.detour(c, stop, _ask(near_mi=16), "k", "road") is None


def test_only_the_cafe_leg_keeps_an_in_and_out(monkeypatch):
    side = _destination(*TOWN, 90, 0.5)
    line = [START, TOWN, side, TOWN, _destination(*TOWN, 0, 1)]

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"features": [{"geometry": {"coordinates": [[lo, la, 200.0]
                                                               for la, lo in line]},
                                  "properties": {"summary": {"distance": 16000.0}}}]}
    monkeypatch.setattr(routing.requests, "post", lambda *a, **k: Resp())
    pts = [[START[1], START[0]], [TOWN[1], TOWN[0]]]
    assert side not in routing._ors_directions("k", "p", pts, 5).coords
    kept = routing._ors_directions("k", "p", pts, 5, keep_spurs=True)
    assert side in kept.coords and kept.dist_km == 16.0

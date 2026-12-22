"""Offline tests for the optional cafe stop (cafes.py, `cafe_stop`)."""
import datetime as dt

import pytest
import requests

from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import NORTH_WIND, START, TEMPO_2X12, _out_back, _plan, _stub_planner
import webapp
from windroute import cafes, planner, routing
from windroute import hours as opening
from windroute.geometry import _destination
from windroute.models import Wind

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
    new, left = cafes.detour(c, stop, _ask(), "k", "road")
    assert new is None and not left.included and left.visit_measured
    assert left.visit_km == pytest.approx(28.5, abs=.1)         # what going would cost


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
    res = _planned(monkeypatch, [_cafe(east_m=500, hours="Mo-Sa 07:00-15:00")],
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
    stop = res.options[0].candidate.cafe
    assert not stop.included and stop.visit_km > 1.0 and stop.detour_km == 0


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
    new, left = cafes.detour(c, stop, _ask(near_mi=16), "k", "road")
    assert new is None and left.visit_km > 1.8                  # there and back at least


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


# --------------------------------------------------------------------------- #
# Dec 22 live test: timing, honest detours, time targets
# --------------------------------------------------------------------------- #
def _at_km(km, name, hours="", east_m=0):
    return _cafe(east_m, _destination(*START, 0.0, km), name, hours)


def _arrive(start, mph=17.0):
    return lambda km: start + dt.timedelta(hours=km / (mph * 1.609344))


SUNDAY_1PM = dt.datetime(2026, 12, 27, 13, 0)


def _one_way(km=50.0):
    """A straight 50 km line, so each cafe is passed once."""
    from windroute.models import Candidate
    pts = [_destination(*START, 0.0, 0.5 * i) for i in range(int(km * 2) + 1)]
    return Candidate(coords=pts, distance_km=km, ascent_m=0, paved_frac=1, unpaved_frac=0,
                     road_names=["Race St"] * len(pts))


def test_with_no_mile_asked_for_a_late_cafe_loses_to_one_past_half_way():
    c = _one_way()
    late, mid = _at_km(46, "Late"), _at_km(30, "Middle")        # 92% and 60% round
    s = cafes.best_stop(c, [late, mid], _ask(), _arrive(SUNDAY_1PM))
    assert s.cafe.name == "Middle"
    found, why = cafes.stops(c, [late], _ask(), _arrive(SUNDAY_1PM))
    assert found == [] and "Late" in why and "not a stop on the way" in why
    assert cafes.best_stop(c, [late, mid], _ask(near_mi=29)).cafe.name == "Late"


def test_a_cafe_closed_or_about_to_close_is_never_picked():
    c = _one_way()                                              # km 30 at 14:06, a Sunday
    go = _arrive(SUNDAY_1PM)
    for hours, reason in (("Mo-Su 07:00-14:30", "closes at 14:30"),
                          ("Mo-Sa 07:00-18:00", "is closed when")):
        found, why = cafes.stops(c, [_at_km(30, "Shut", hours)], _ask(), go)
        assert found == [] and reason in why
    ok = _at_km(30, "Open", "Mo-Su 07:00-14:40")
    assert cafes.best_stop(c, [ok], _ask(), go).cafe.name == "Open"


def test_known_open_beats_unknown_hours_but_unknown_is_kept():
    c = _one_way()
    known, unknown = _at_km(26, "Known", "24/7"), _at_km(30, "Unknown", "sunrise-sunset")
    go = _arrive(SUNDAY_1PM)
    assert cafes.best_stop(c, [unknown, known], _ask(), go).cafe.name == "Known"
    assert cafes.best_stop(c, [unknown], _ask(), go).cafe.name == "Unknown"


def test_a_cafe_on_the_line_beats_one_over_300_m_off():
    c = _one_way()
    s = cafes.best_stop(c, [_at_km(30, "Off", east_m=1400), _at_km(21, "On")], _ask())
    assert s.cafe.name == "On"


def _timed(monkeypatch, found, router, minutes=120, length=54.1, **kw):
    _stub_planner(monkeypatch)
    sizes = []

    def gen(lat=None, lng=None, target_km=None, ride_type=None, api_key=None, n=8, **k):
        sizes.append(target_km)
        return [_out_back(length / 2 * target_km / 54.72)]      # 54.72 km = 2 h at 17 mph
    monkeypatch.setattr(planner.engine, "generate_candidates", gen)
    monkeypatch.setattr(planner.engine, "get_wind", lambda *a, **k: CALM)
    monkeypatch.setattr(cafes, "cafes_near", lambda *a, **k: found)
    monkeypatch.setattr(routing, "_ors_directions", router)
    return sizes, planner.plan_routes(
        "40.104,-88.2402", start="2026-12-27 13:00", fast_roads=False, service_roads=False,
        wind_exposure=False, corrections=False, duration_min=minutes, cafe_stop={}, **kw)


CALM = Wind(direction_from_deg=0.0, speed_mph=1.0, gust_mph=2.0,
            valid_time="2026-12-27T13:00")


def _winding_leg(extra_km):
    def go(key, profile, pts, timeout, keep_spurs=False):
        leg = _leg_through([])(key, profile, pts, timeout, keep_spurs)
        a, door, b = leg.coords
        side = _destination(*door, 90, extra_km / 2)            # ride the extra, really
        return leg._replace(dist_km=leg.dist_km + extra_km, eles=[],
                            coords=[a, door, side, door, b],
                            names=["Main St"] * 4 + ["end"])
    return go


def test_a_detour_that_makes_the_ride_long_shrinks_the_route(monkeypatch):
    sizes, res = _timed(monkeypatch, [_at_km(20, "Miele", "24/7", east_m=1200)],
                        _winding_leg(2.5))
    top = res.options[0].candidate
    assert len(sizes) > 1 and min(sizes) < sizes[0]             # a smaller route was made
    assert abs(top.time_error) <= planner.TIME_TOLERANCE
    assert top.cafe.included and top.cafe.rerouted and top.cafe.detour_km > 2
    assert not any(n.startswith("time:") for n in res.notes)


def test_when_no_size_works_the_route_is_left_alone_with_the_real_detour(monkeypatch):
    monkeypatch.setattr(planner, "CAFE_RESIZES", 0)
    _, res = _timed(monkeypatch, [_at_km(20, "Miele", "24/7", east_m=1200)],
                    _winding_leg(2.5))
    top = res.options[0].candidate
    assert abs(top.time_error) <= planner.TIME_TOLERANCE        # the ride asked for
    assert not top.cafe.included and top.cafe.visit_km > 2 and top.cafe.visit_measured
    assert top.distance_km == pytest.approx(54, abs=.5)


@pytest.mark.parametrize("fails_at", [1, 2])
def test_a_rate_limit_on_an_extra_call_never_loses_the_plan(monkeypatch, fails_at):
    calls = []

    def limited(*a, **k):
        calls.append(1)
        if len(calls) >= fails_at:
            raise requests.HTTPError("429 Client Error: Too Many Requests")
        return _winding_leg(2.5)(*a, **k)
    _, res = _timed(monkeypatch, [_at_km(20, "Miele", "24/7", east_m=1200)], limited)
    top = res.options[0].candidate
    assert not top.cafe.included and top.cafe.visit_km > 2
    assert abs(top.time_error) <= planner.TIME_TOLERANCE


def test_an_option_that_goes_to_the_cafe_leads_unless_its_mostly_path():
    def opt(score, path=0.0, **stop):
        c = _out_back(20.0)
        c.total_score, c.path_frac, c.time_error = score, path, 0.01
        c.cafe = cafes.Stop(_cafe(), 20, stop.pop("off", 0.0), **stop)
        return planner.engine.RouteOption(c)
    passes_by, trail, goes = opt(.7, off=1.5), opt(.6, path=.62), opt(.5, path=.16)
    options = [passes_by, trail, goes]
    planner._cafe_first(options, .15)
    assert options == [goes, passes_by, trail]
    options = [passes_by, trail]
    planner._cafe_first(options, .15)
    assert options[0] is passes_by


def test_the_time_note_is_about_the_routes_shown():
    def opt(err, cafe=None):
        c = _out_back(20.0)
        c.time_error, c.cafe, c.ride_hours = err, cafe, 2 * (1 + err)
        return planner.engine.RouteOption(c, reasons=["x"])
    long, good = opt(.102), opt(-.01)
    options = [long, good, opt(.001)]
    assert planner._on_time_first(options, [], CALM, 17.0)
    assert options[0] is good and long in options
    planner.engine.scoring.relabel_options(options, CALM, "road", 54.7, 120)
    assert (options[0].role, options[0].headline) == ("recommended", "Top pick")
    assert [o.role for o in options[1:]] == ["alternative"] * 2
    # one that wasn't shown takes the last slot
    options, spare = [opt(.1), opt(.2)], opt(.02).candidate
    assert planner._on_time_first(options, [spare], CALM, 17.0)
    assert options[0].candidate is spare and len(options) == 2


def test_the_tool_says_whether_the_route_goes_there():
    import mcp_server
    when = SUNDAY_1PM
    cafe = _at_km(30, "Miele")
    left = mcp_server._cafe_dict(cafes.Stop(cafe, 30, 1.407, hours_in=1, visit_km=4.0), when, 55, {})
    assert not left["included_in_route"] and left["detour_if_visited_mi"] == 2.5
    assert "does NOT go there" in left["note"] and "hours aren't known" in left["note"]
    went = mcp_server._cafe_dict(cafes.Stop(
        _at_km(30, "Miele", "Mo-Su 07:00-15:00"), 30, .02, 1.6, 1, rerouted=True), when, 55, {})
    assert went["included_in_route"] and went["closes_at"] == "15:00"
    assert went["detour_added_mi"] == 1.0 and "detour_if_visited_mi" not in went


def test_no_suitable_cafe_is_null_with_the_reason(monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(cafes, "cafes_near", lambda *a, **k: [_cafe(hours="Mo-Fr 07:00-15:00")])
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    _, a = _run([INIT, _call("plan_route", {"start": "CBC", "start_time": "2026-12-19T09:00",
                                            "distance": 24, "cafe_stop": {}})])   # a Saturday
    out = _result(a)
    assert all(o["cafe"] is None and o["cafe_note"] for o in out["options"])
    assert any("closed when" in o["cafe_note"] for o in out["options"])


@pytest.mark.parametrize("text, when, closes", [
    ("Mo-Fr 07:00-16:30; Sa 07:00-17:00; Su 07:00-15:00", "2026-12-27T14:51", "15:00"),
    ("Mo-Fr 07:00-16:30, Sa 08:00-14:00", "2026-12-26T09:00", "14:00"),
    ("Mo-Su 07:00-15:00; Su off", "2026-12-27T10:00", False),
    ("Fr,Sa 18:00-01:00", "2026-12-27T00:30", "01:00"),
    ("07:00-11:00,13:00-17:00", "2026-12-27T12:00", False),
    ("Mo-Sa 06:00-20:00; PH off", "2026-12-26T09:00", "20:00"),
    ("24/7", "2026-12-27T03:00", "00:00"),
    ("sunrise-sunset", "2026-12-27T12:00", None), ("", "2026-12-27T12:00", None),
    ("Apr-Oct: 07:00-15:00", "2026-12-27T12:00", None),
    ('07:00-15:00 "ring first"', "2026-12-27T12:00", None)])
def test_opening_hours(text, when, closes):
    got = opening.closes(text, dt.datetime.fromisoformat(when))
    assert (f"{got:%H:%M}" if got else got) == closes


def test_coffee_shops_and_bakeries_come_before_other_cafes():
    assert not cafes.is_coffee({"amenity": "cafe", "name": "Clean Eatz"})
    for tags in ({"amenity": "cafe", "cuisine": "coffee_shop;sandwich", "name": "Krema"},
                 {"shop": "bakery", "name": "Mel's"}, {"shop": "coffee", "name": "Beans"},
                 {"amenity": "cafe", "name": "Gost Coffee Roasters"}):
        assert cafes.is_coffee(tags)
    c = _out_back(20.0)
    meals = _cafe(at=_destination(*START, 0.0, 16.0), name="Clean Eatz")     # 60% round
    coffee = cafes.Cafe("Krema", *_destination(*START, 0.0, 17.5), "", True)
    stop = cafes.best_stop(c, [meals, coffee], _ask())
    assert stop.cafe.name == "Krema"
    assert cafes.best_stop(c, [meals], _ask()).cafe.name == "Clean Eatz"      # better than none


def _cafe_note(*a):
    import mcp_server
    return mcp_server._cafe_dict(*a)


def test_a_late_stop_is_kept_but_says_so():
    when = dt.datetime(2026, 12, 27, 13)
    stop = cafes.Stop(_cafe(name="Gost Coffee Roasters"), 47.0, 0.0)
    said = _cafe_note(stop, when, 57.3, {})
    assert "late in the ride (82% of the way round)" in said["note"]
    assert "late" not in _cafe_note(stop, when, 57.3, {"near_mi": 29})["note"]
    assert "late" not in _cafe_note(stop, when, 80.0, {})["note"]

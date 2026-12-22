"""Offline tests for the roads efforts are placed on: never a path or a nameless way,
clean roads before ones with stops / rough surface / traffic, and `road_quality`."""
import pickle

import pytest

from tests.test_workout import NORTH_WIND, START, TEMPO_2X12, _out_back
from windroute import planner, routing, surface, workout
from windroute.geometry import _destination

ONE = {"efforts": TEMPO_2X12["efforts"][:1], "warmup_min": 5}


def _named(c, *spans):
    """`c` with RoadNames: spans = (from_km, name, waytype, suit, paved) in order."""
    names = []
    for k in range(len(c.coords)):
        km = k * 0.5
        s = [x for x in spans if x[0] <= km][-1]
        names.append(routing.RoadName(*s[1:]))
    c.road_names = names
    return c


def _fit(c, spec=ONE):
    return workout.fit_workout(c, NORTH_WIND, workout.parse_workout(spec), 17.0)


def _hazards(points=(), rough=()):
    """Every tile around the start covered, with these points / rough segments."""
    d = surface.SERVICE_TILE_DEG
    i0, j0 = int(START[0] // d), int(START[1] // d)
    tiles = {(i, j): ([], []) for i in range(i0 - 1, i0 + 32) for j in range(j0 - 2, j0 + 2)}
    for la, lo, kind in points:
        tiles[(int(la // d), int(lo // d))][0].append((la, lo, kind))
    for a, b in rough:
        for t in surface._cells_along(a, b, d):
            tiles[t][1].append((a, b))
    return surface.Hazards(tiles)


def _checked(c, points=(), rough=()):
    c.road_checks = surface.RoadChecks(hazards=_hazards(points, rough))
    return c


def _at(km, east_m=0.0):
    p = _destination(*START, 0.0, km)
    return _destination(*p, 90, east_m / 1000) if east_m else p


QUIET = (0, "Race St", 3, 8, True)


def test_no_effort_on_a_path_or_a_nameless_way():
    for bad in ((0, "Old Plank Road Trail", 6, 9, True), (0, "", 3, 8, True)):
        assert not _fit(_named(_out_back(20.0), bad)).fits
        fit = _fit(_named(_out_back(20.0), bad, (6, *QUIET[1:])))
        assert fit.fits and fit.placements[0].start_km >= 5.8
    # the router says it's a street: its name doesn't make it a trail
    assert _fit(_named(_out_back(20.0), (0, "Black Hawk Trail", 3, 8, True))).fits
    # read from a file there's no way type, so the name decides
    c = _out_back(20.0, out_name="Old Plank Road Trail", back_name="Old Plank Road Trail")
    assert not _fit(c).fits


def test_a_file_without_road_names_can_still_hold_efforts():
    c = _out_back(20.0, out_name="", back_name="")
    c.names_known = False
    fit = _fit(c)
    assert fit.fits and fit.placements[0].road_quality == "unknown"


def test_a_clean_stretch_beats_one_with_stops():
    c = _named(_out_back(24.0), QUIET)
    first = _fit(c).placements[0]
    stops = [(*_at(km), "stop sign") for km in (4, 5, 6, 7, 8)]
    pl = _fit(_checked(_named(_out_back(24.0), QUIET), stops)).placements[0]
    assert first.start_km < 5 and pl.start_km >= 7.8
    assert pl.road_quality == "good" and "no stops mapped" in pl.road_note


def test_the_only_window_is_returned_but_marked_poor():
    stops = [(*_at(k), "stop sign") for k in (2.5, 3.5, 4.5, 5.5, 6.5)]
    fit = _fit(_checked(_named(_out_back(7.5), QUIET), stops))
    assert fit.fits
    pl = fit.placements[0]
    assert pl.road_quality == "poor" and "stop signs" in pl.road_note
    assert pl.to_dict()["road_quality"] == "poor"


def test_quality_levels_and_missing_data():
    def rate(c):
        pl = _fit(c).placements[0]
        return pl.road_quality, pl.road_note
    # nothing read about stops / surface: unknown, never good
    q, note = rate(_named(_out_back(20.0), QUIET))
    assert q == "unknown" and "stop signs and lights not known" in note
    q, note = rate(_checked(_named(_out_back(20.0), (0, "Race St", 3, 8, None))))
    assert q == "unknown" and "surface not known" in note
    assert rate(_out_back(20.0))[0] == "unknown"
    # everything read
    assert rate(_checked(_named(_out_back(20.0), QUIET)))[0] == "good"
    assert rate(_checked(_named(_out_back(20.0), (0, "IL 47", 1, 5, True))))[0] == "poor"
    assert rate(_checked(_named(_out_back(20.0), (0, "Dirt Rd", 3, 8, False))))[0] == "poor"
    one = [(*_at(k), "rail crossing") for k in (4.0, 8.0, 12.0, 16.0)]
    q, note = rate(_checked(_named(_out_back(20.0), QUIET), one))
    assert q == "ok" and note == "1 rail crossing"
    rough = [(_at(0), _at(20))]
    assert rate(_checked(_named(_out_back(20.0), QUIET), rough=rough))[0] == "poor"


def test_a_side_roads_stop_sign_does_not_count():
    c = _checked(_named(_out_back(7.5), QUIET),
                 [(*_at(k, east_m=15), "stop sign") for k in (3, 4, 5, 6)])
    assert _fit(c).placements[0].road_quality == "good"
    assert surface._hazard_kind({"highway": "stop", "stop": "minor"}) is None


def test_both_stop_signs_of_one_junction_count_once():
    pts = [(*_at(km), "stop sign") for km in (4.99, 5.01)]
    p = workout.route_profile(_checked(_named(_out_back(8), QUIET), pts), NORTH_WIND, 17.0)
    out = [km for km, _ in p.stops if km < 8]
    assert len(out) == 1


def test_hazard_read_is_cached_by_tile_and_keeps_only_whats_real(monkeypatch):
    surface.clear_hazard_cache()
    calls = []

    def fake(query, *a, **k):
        calls.append(query)
        la, lo = _at(1)
        return [{"type": "node", "lat": la, "lon": lo, "tags": {"highway": "stop"}},
                {"type": "node", "lat": la, "lon": lo, "tags": {"highway": "stop",
                                                                "stop": "minor"}},
                {"type": "way", "tags": {"highway": "tertiary", "surface": "gravel"},
                 "geometry": [{"lat": p[0], "lon": p[1]} for p in (_at(1), _at(2))]}]
    monkeypatch.setattr(surface, "overpass_json", fake)
    run = [_at(k / 10) for k in range(30)]
    h = surface.hazards_for([run])
    assert h.covers(_at(1)) and not h.covers(_at(20))
    assert [q[2] for q in h.on(_at(0.95), _at(1.05))] == ["stop sign"]
    assert h.rough(_at(1.4), _at(1.5)) and not h.rough(_at(2.5), _at(2.6))
    surface.hazards_for([run])
    assert len(calls) == 1
    surface.clear_hazard_cache()


def test_a_failed_read_leaves_unknown_and_a_note(monkeypatch):
    def down(*a, **k):
        raise RuntimeError("no Overpass")
    monkeypatch.setattr(surface, "hazards_for", down)
    c = _named(_out_back(20.0), QUIET)
    wk = workout.parse_workout(ONE)
    note = planner._check_effort_roads([c], NORTH_WIND, wk, 17.0, None)
    assert "marked unknown" in note
    assert _fit(c).placements[0].road_quality == "unknown"


def test_non_workout_plans_never_read_effort_roads(monkeypatch):
    from tests.test_workout import _plan, _stub_planner
    _stub_planner(monkeypatch)
    monkeypatch.setattr(planner, "_check_effort_roads",
                        lambda *a, **k: pytest.fail("no efforts, nothing to check"))
    assert _plan().ranked and _plan(workout={"efforts": []}).ranked


def test_road_name_keeps_its_surface():
    extras = {"surface": {"values": [[0, 1, 3], [1, 2, 10], [2, 3, 0]]}}
    names = routing._with_road_class(["a", "b", "c", "c"], extras)
    assert [n.paved for n in names] == [True, False, None, None]
    assert pickle.loads(pickle.dumps(names[1])).paved is False


def test_a_long_straight_is_one_box_in_the_query():
    assert surface._strips([(i, 5) for i in range(10)]) == [(0, 5, 9, 5)]
    boxes = surface._strips([(i, 5) for i in range(10)] + [(9, 6), (9, 7)])
    covered = {(i, j) for a, b, c, d in boxes for i in range(a, c + 1) for j in range(b, d + 1)}
    assert len(boxes) <= 3 and covered == {(i, 5) for i in range(10)} | {(9, 6), (9, 7)}


def test_between_routes_the_wind_beats_the_road():
    """Stops choose the place on a route; they don't make a clean road with a worse wind
    line outrank a better one."""
    stops = [(*_at(k), "stop sign") for k in (2.5, 3.5, 4.5, 5.5, 6.5)]
    windy, clean = _named(_out_back(7.5), QUIET), _named(_out_back(7.5), QUIET)
    _checked(windy, stops), _checked(clean)
    windy.total_score, clean.total_score = 1.05, 1.0       # a slightly better wind line
    wk = workout.parse_workout(ONE)
    ranked = workout.apply_workout([clean, windy], NORTH_WIND, wk, 17.0)
    assert ranked[0] is windy and windy.workout_fit.placements[0].road_quality == "poor"
    windy.total_score = clean.total_score = 1.0            # the same: now the road decides
    assert workout.apply_workout([windy, clean], NORTH_WIND, wk, 17.0)[0] is clean

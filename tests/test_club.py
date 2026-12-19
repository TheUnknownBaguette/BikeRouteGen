"""Club mode (windroute/club.py): club roads, exits, the club-loop shape, the planner
and web wiring. Offline: rides are synthetic, the routing service is stubbed."""
import json

import pytest

import webapp
from windroute import club, engine, planner, routing
from windroute.geometry import _destination
from windroute.models import Candidate, Wind

START = (40.1107, -88.2320)


def _line(p, bearing, km, step_km=0.02):
    n = int(km / step_km)
    return [_destination(p[0], p[1], bearing, step_km * i) for i in range(n + 1)]


def _ride(name, out_bearing, split_km, branch_bearing):
    """Out of town due `out_bearing` for split_km, then off on `branch_bearing`, and
    straight back (enough of a ride for the exit finder)."""
    a = _line(START, out_bearing, split_km)
    b = _line(a[-1], branch_bearing, 6.0)[1:]
    there = a + b
    return {"file": name, "coords": there + there[-2::-1]}


STARTS = [{"id": "a", "name": "Shop", "lat": START[0], "lng": START[1]}]


# -- reading ride files ------------------------------------------------------- #
def test_reads_tcx_and_gpx(tmp_path):
    (tmp_path / "r.tcx").write_text(
        '<?xml version="1.0"?><TrainingCenterDatabase xmlns="http://www.garmin.com/'
        'xmlschemas/TrainingCenterDatabase/v2"><Courses><Course><Track>'
        '<Trackpoint><Position><LatitudeDegrees>40.1</LatitudeDegrees>'
        '<LongitudeDegrees>-88.2</LongitudeDegrees></Position></Trackpoint>'
        '<Trackpoint><Position><LatitudeDegrees>40.2</LatitudeDegrees>'
        '<LongitudeDegrees>-88.3</LongitudeDegrees></Position></Trackpoint>'
        '</Track></Course></Courses></TrainingCenterDatabase>')
    (tmp_path / "r.gpx").write_text(
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        '<trkpt lat="40.1" lon="-88.2"/><trkpt lat="40.2" lon="-88.3"/></trkseg></trk></gpx>')
    assert club.read_track(tmp_path / "r.tcx") == [(40.1, -88.2), (40.2, -88.3)]
    assert club.read_track(tmp_path / "r.gpx") == [(40.1, -88.2), (40.2, -88.3)]
    assert len(club.read_rides(tmp_path)) == 1          # same ride twice: kept once


# -- club roads ---------------------------------------------------------------- #
def test_town_fraction_counts_only_in_town_riding():
    road = _line(START, 90, 10)
    roads = club.ClubRoads(club.road_cells([{"coords": road}]))
    assert roads.town_fraction(road, START, 6.5) == pytest.approx(1.0)
    parallel = _line(_destination(*START, 0, 0.3), 90, 5)    # a street 300 m north
    assert roads.town_fraction(parallel, START, 6.5) == pytest.approx(0.0)
    # half on the club road, half on the parallel street
    mixed = _line(START, 90, 2) + _line(_destination(*START, 0, 0.3), 90, 2)
    assert 0.3 < roads.town_fraction(mixed, START, 6.5) < 0.7


# -- exits ----------------------------------------------------------------------- #
def test_exit_ends_where_the_rides_spread_out():
    rides = [_ride(f"e{k}", 90, 7.0, b) for k, b in enumerate((30, 60, 120, 150))]
    exits = club.find_exits(rides, STARTS, START)
    assert len(exits) == 1
    ex = exits[0]
    assert 80 <= ex["bearing"] <= 100
    assert 6.0 <= ex["end_km"] <= 7.6                   # the split point, ~7 km out
    assert ex["rides"] == 8                             # 4 rides, out + home


def test_exit_waypoints_spread_along_the_exit():
    path = [list(p) for p in _line(START, 90, 6)]
    wps = club.exit_waypoints(path, n=4)
    assert len(wps) == 4 and wps[-1] == tuple(path[-1])


def test_load_and_exits_for(tmp_path):
    rides = [_ride(f"e{k}", 90, 7.0, b) for k, b in enumerate((30, 60, 120, 150))]
    exits = club.find_exits(rides, STARTS, START)
    exits[0]["enabled"] = True
    (tmp_path / "club.json").write_text(json.dumps(
        {"name": "Test club", "starts": STARTS, "club_road_weight": 0.4}))
    (tmp_path / "club_data.json").write_text(json.dumps(
        {"exits": exits, "cells": [list(c) for c in club.road_cells(rides)], "town_km": 6.5}))
    c = club.load(tmp_path / "club.json")
    assert c.name == "Test club" and c.weight == 0.4
    got = c.exits_for("a")
    assert len(got) == 1 and got[0]["km"] > 6
    exits[0]["enabled"] = False
    (tmp_path / "club_data.json").write_text(json.dumps({"exits": exits, "cells": []}))
    assert club.load(tmp_path / "club.json").exits_for("a") == []


# -- the club-loop shape ------------------------------------------------------------ #
def _ex(name, bearing, km=5.0, home_only=False):
    return {"id": name, "name": name, "bearing": bearing, "km": km,
            "home_only": home_only, "waypoints": [_destination(*START, bearing, km)]}


def test_route_plan_follows_the_wind_and_varies():
    exits = [_ex("N", 0), _ex("E", 90), _ex("S", 180), _ex("W", 270),
             _ex("E2", 80, home_only=True)]
    out, home = routing._club_route_plan(exits, 175, 0)
    assert out["id"] == "S" and home is out                 # into the wind, same way back
    outs = {routing._club_route_plan(exits, 175, i)[0]["id"] for i in range(3)}
    assert "E2" not in outs                                  # home-only never leads out
    out, home = routing._club_route_plan(exits, 85, 3)       # second round: next exit home
    assert out["id"] == "E" and home["id"] == "E2"


def test_short_rides_drop_exits_that_leave_no_loop():
    exits = [_ex("near", 0, km=3), _ex("far", 90, km=12)]
    assert [e["id"] for e in routing.club_exits_for_ride(exits, 30)] == ["near"]
    assert routing.club_exits_for_ride(exits, 5) == []


def test_club_loop_routes_through_the_exit(monkeypatch):
    seen = {}

    def fake_ors(api_key, profile, coordinates, timeout):
        seen["pts"] = coordinates
        co = [(p[1], p[0]) for p in coordinates]
        return co, None, 40.0, 1.0, 0.0, 0.0, 0.0, 0.0, [""] * len(co), 0.0

    monkeypatch.setattr(routing, "_ors_directions", fake_ors)
    ex = _ex("S", 180, km=5)
    ex["waypoints"] = [_destination(*START, 180, k) for k in (1.25, 2.5, 3.75, 5)]
    c = routing._make_club_loop("k", "cycling-regular", *START, 48, 180, 0, [ex], 40)
    pts = [(p[1], p[0]) for p in seen["pts"]]
    assert c.shape == "club loop"
    assert pts[0] == START and pts[-1] == START
    assert pts[1:5] == [tuple(w) for w in ex["waypoints"]]           # out by the exit
    assert pts[-5:-1] == [tuple(w) for w in ex["waypoints"][::-1]]   # and home by it


# -- scoring -------------------------------------------------------------------------- #
def _cand(frac):
    co = _line(START, 90, 5) + _line(START, 90, 5)[-2::-1]
    return Candidate(coords=co, distance_km=10.0, ascent_m=0.0, paved_frac=1.0,
                     unpaved_frac=0.0, shape="loop", club_frac=frac)


def test_club_bonus_only_in_club_mode():
    wind = Wind(270, 10, 15, "2026-10-19T08:00")
    a, b = _cand(0.9), _cand(0.1)
    engine.evaluate([a, b], wind, "road", 10.0)
    assert a.total_score == b.total_score                  # main site: no effect
    from dataclasses import replace
    w = replace(engine.weights_for(None), w_club=0.5)
    engine.evaluate([a, b], wind, "road", 10.0, weights=w)
    assert a.total_score - b.total_score == pytest.approx(0.4)


# -- planner + web ----------------------------------------------------------------------- #
def _test_club():
    exits = [{"id": "S", "name": "S via First St", "bearing": 180.0, "enabled": True,
              "home_only": False, "paths": {"a": [list(p) for p in _line(START, 180, 5)]}}]
    return club.Club(name="Test club", starts=STARTS + [
        {"id": "b", "name": "Other", "lat": 40.104, "lng": -88.2402}],
        exits=exits, roads=club.ClubRoads(club.road_cells([{"coords": _line(START, 180, 8)}])),
        weight=0.5, center=START)


def test_planner_club_mode(monkeypatch):
    seen = {}

    def fake_generate(lat, lng, target_km, ride_type, api_key, **kw):
        seen.update(kw, lat=lat, lng=lng)
        co = _line((lat, lng), 180, 8) + _line((lat, lng), 180, 8)[-2::-1]
        return [Candidate(coords=co, distance_km=16, ascent_m=0, paved_frac=1,
                          unpaved_frac=0, shape="club loop")]

    monkeypatch.setattr(planner.engine, "generate_candidates", fake_generate)
    monkeypatch.setattr(planner.engine, "get_wind",
                        lambda *a, **k: Wind(180, 8, 10, "2026-10-19T08:00"))
    r = planner.plan_routes("ignored", 10, club=_test_club(), club_start="a",
                            api_key="k", fast_roads=False, corrections=False,
                            wind_exposure=False)
    assert (seen["lat"], seen["lng"]) == START
    assert r.location_label == "Shop"
    assert seen["shapes"].count("club loop") == 3          # alternates with the rest
    assert seen["club_exits"] and seen["club_exits"][0]["id"] == "S"
    assert r.ranked[0].club_frac > 0.9


def test_web_club_mode(monkeypatch):
    c = _test_club()
    monkeypatch.setattr(webapp, "CLUB", c)
    monkeypatch.setattr(webapp, "CLUB_HOSTS", set())        # whole site is the club
    monkeypatch.setattr(webapp, "_rate_limited", lambda ip: False)
    page = webapp.app.test_client().get("/").data.decode()
    assert 'name="club_start"' in page and "Plan a club ride" in page
    assert 'name="ride_area"' not in page
    # "Your address": the address search is there, but hidden until it's picked
    assert 'value="own"' in page and '<div id="own-start" hidden>' in page
    assert 'id="location"' in page and ">Full planner</a>" in page
    seen = {}

    def fake_plan(**kw):
        seen.update(kw)
        raise ValueError("stop here")

    monkeypatch.setattr(webapp.planner, "plan_routes", fake_plan)
    webapp.app.test_client().post("/plan", data={"club_start": "b", "distance": "20"})
    assert seen["club"] is c and seen["club_start"] == "b" and seen["ride_area"] is None
    webapp.app.test_client().post("/plan", data={"club_start": "nope", "distance": "20"})
    assert seen["club_start"] == "a"                       # unknown start -> the first
    webapp.app.test_client().post("/plan", data={"club_start": "own", "distance": "20",
                                                 "location": "Urbana, IL"})
    assert seen["club"] is c and seen["club_start"] == "own"
    assert seen["location"] == "Urbana, IL"


def test_one_service_serves_both_sites_by_host(monkeypatch):
    c = _test_club()
    c.embed_on = ["https://illinicycling.org"]
    monkeypatch.setattr(webapp, "CLUB", c)
    monkeypatch.setattr(webapp, "CLUB_HOSTS", {"routes.example.org"})
    client = webapp.app.test_client()
    main = client.get("/", base_url="https://windroute.onrender.com")
    assert 'id="location"' in main.data.decode() and "club_start" not in main.data.decode()
    assert main.headers["X-Frame-Options"] == "DENY"
    assert "data-brand" not in main.data.decode()               # no club theme on the main site
    assert "frame-ancestors 'none'" in main.headers["Content-Security-Policy"]
    clubpage = client.get("/", base_url="https://routes.example.org")
    assert 'name="club_start"' in clubpage.data.decode()
    assert "X-Frame-Options" not in clubpage.headers        # the club's site may embed it
    assert ("frame-ancestors https://illinicycling.org"
            in clubpage.headers["Content-Security-Policy"])


def test_club_plans_use_the_club_key(monkeypatch):
    monkeypatch.setenv("ORS_API_KEY", "main-key")
    monkeypatch.setenv("CLUB_ORS_API_KEY", "club-key")
    assert webapp._ors_key(None) == "main-key"
    assert webapp._ors_key(_test_club()) == "club-key"
    monkeypatch.delenv("CLUB_ORS_API_KEY")
    assert webapp._ors_key(_test_club()) == "main-key"


def test_main_site_has_no_club():
    if webapp.CLUB is None:
        page = webapp.app.test_client().get("/").data.decode()
        assert 'id="location"' in page and "club_start" not in page


# -- the club's own routes ("club route") -------------------------------------------- #
def test_route_names_from_file_names():
    assert club.nice_name("Buck_s_Pond (1)") == "Buck's Pond"
    assert club.nice_name("Around_the_Crick-_IC_Fast_Ride") == "Around the Crick \u2013 IC Fast Ride"
    assert club.nice_name("St._Joe_") == "St. Joe"
    assert club.nice_name("tolono-pesotum_from_cbc") == "Tolono-Pesotum from CBC"
    assert club.tidy_case("tour de mahomet via the farms") == "Tour de Mahomet via the Farms"
    assert club.tidy_case("Tour de Mahomet") == "Tour de Mahomet"     # author's caps kept
    assert club.tidy_case("Tolono-Philo Loop from cbc") == "Tolono-Philo Loop from CBC"
    assert club.tidy_case("Bondville w Parkland") == "Bondville w/ Parkland"
    assert club.tidy_case("low w sang") == "Low w/ Sang"


def test_cue_roads_and_unnamed_turns():
    assert club._cue_road("Turn left onto South First Street") == "South First Street"
    assert club._cue_road("Turn right") is None
    assert club._cue_road("Turn left toward Savoy") is None
    co = _line(START, 90, 3)
    cues = [(co[50][0], co[50][1], "Turn left onto Main St"),
            (co[100][0], co[100][1], "Turn right")]
    names = club._point_names(co, cues)
    assert names[49] != "Main St" and names[50] == "Main St"
    assert names[100].startswith(club.UNNAMED)              # its own unnamed stretch
    from windroute.cues import shown
    assert shown(names[100]) == "" and shown("Main St") == "Main St"


def test_unnamed_turn_still_gets_a_cue():
    from windroute import cues
    a = _line(START, 90, 1)
    b = _line(a[-1], 0, 1)[1:]
    co = a + b
    names = ["Main St"] * len(a) + [cues.UNNAMED + "7"] * len(b)
    got = cues.make_cues(co, names)
    assert len(got) == 1 and got[0]["text"] == "Turn left" and got[0]["road"] == ""


def test_library_candidates_filter_and_reverse():
    c = _test_club()
    loop = _line(START, 90, 10) + _line(START, 90, 10)[-2::-1]
    c.library = [
        {"name": "Fits", "start": "a", "km": 20.0, "loop": True,
         "coords": [list(p) for p in loop], "eles": [], "names": [[0, "Main St"]]},
        {"name": "Too long", "start": "a", "km": 60.0, "loop": True,
         "coords": [list(p) for p in loop], "eles": [], "names": []},
        {"name": "Other start", "start": "b", "km": 20.0, "loop": False,
         "coords": [list(p) for p in loop], "eles": [], "names": []},
    ]
    got = c.library_candidates("a", 20.0, 3.0)
    assert [x.label for x in got] == ["Fits", "Fits (reversed)"]
    assert all(x.shape == "club route" for x in got)
    assert got[1].coords == got[0].coords[::-1]


def test_planner_does_not_force_a_club_route(monkeypatch):
    """The club's own rides compete like any route: no pick is reserved for them,
    and one far off the asked distance isn't offered at all."""
    def fake_generate(lat, lng, target_km, ride_type, api_key, **kw):
        co = _line((lat, lng), 0, 8) + _line((lat, lng), 0, 8)[-2::-1]
        return [Candidate(coords=co, distance_km=16, ascent_m=0, paved_frac=1,
                          unpaved_frac=0, shape="loop")]

    monkeypatch.setattr(planner.engine, "generate_candidates", fake_generate)
    monkeypatch.setattr(planner.engine, "get_wind",
                        lambda *a, **k: Wind(180, 8, 10, "2026-10-19T08:00"))
    # only the top-ranked route makes the picks: nothing may be added after
    monkeypatch.setattr(planner.engine, "select_route_options",
                        lambda ranked, *a, **k: [engine.RouteOption(
                            ranked[0], "recommended", "Best", [])])
    c = _test_club()
    loop = _line(START, 270, 8) + _line(START, 270, 8)[-2::-1]
    c.library = [{"name": name, "start": "a", "km": km, "loop": False,
                  "coords": [list(p) for p in loop], "eles": [], "names": []}
                 for name, km in [("Classic", 16.0), ("Way too long", 24.0)]]
    r = planner.plan_routes("ignored", 10, club=c, club_start="a", api_key="k",
                            fast_roads=False, corrections=False, wind_exposure=False)
    labels = [x.label for x in r.ranked]
    assert "Classic" in labels and "Way too long" not in labels
    assert len(r.options) == 1


def test_country_fraction():
    """Country riding on club roads is counted apart from the in-town share."""
    east = _line(START, 90, 12)
    roads = club.ClubRoads(club.road_cells([{"coords": east}]))
    assert roads.country_fraction(east, START, 4.0) == pytest.approx(1.0)
    assert roads.country_fraction(_line(START, 90, 3), START, 4.0) == 0.0   # town only
    assert roads.country_fraction(_line(START, 200, 12), START, 4.0) == pytest.approx(0.0)


def test_country_weight():
    wind = Wind(270, 10, 15, "2026-10-19T08:00")
    from dataclasses import replace
    on, off = _cand(0.0), _cand(0.0)
    on.club_country_frac = 1.0
    engine.evaluate([on, off], wind, "road", 10.0)
    assert on.total_score == off.total_score                 # main site: no effect
    w = replace(engine.weights_for(None), w_club_country=0.2)
    engine.evaluate([on, off], wind, "road", 10.0, weights=w)
    assert on.total_score - off.total_score == pytest.approx(0.2)


def test_club_results_list_the_picks_and_a_few_more(monkeypatch, tmp_path):
    """Club pages list the picks + the next 5 best; the main site lists every route."""
    def fake_generate(lat, lng, target_km, ride_type, api_key, **kw):
        out = []
        for b in range(0, 360, 40):                        # 9 routes
            co = _line((lat, lng), b, 8) + _line((lat, lng), b, 8)[-2::-1]
            out.append(Candidate(coords=co, distance_km=16, ascent_m=0, paved_frac=1,
                                 unpaved_frac=0, shape="loop"))
        return out

    monkeypatch.setattr(planner.engine, "generate_candidates", fake_generate)
    monkeypatch.setattr(planner.engine, "get_wind",
                        lambda *a, **k: Wind(180, 8, 10, "2026-10-19T08:00"))
    monkeypatch.setattr(planner.engine, "select_route_options",
                        lambda ranked, *a, **k: [engine.RouteOption(
                            ranked[0], "recommended", "Best", [])])
    monkeypatch.setattr(webapp, "OUT_DIR", tmp_path)
    c = _test_club()
    r = planner.plan_routes("ignored", 10, club=c, club_start="a", api_key="k",
                            fast_roads=False, corrections=False, wind_exposure=False)
    kw = dict(unit="mi", ride_type="road", pace=17, distance=10)
    assert len(webapp.build_results(r, club=c, **kw)["routes"]) == 1 + 5
    assert len(webapp.build_results(r, **kw)["routes"]) == 9


@pytest.mark.parametrize("where,in_town", [(_destination(*START, 45, 2.0), True),
                                          (_destination(*START, 45, 30.0), False)])
def test_own_address_leans_on_club_roads_only_in_town(monkeypatch, where, in_town):
    seen = {}

    def fake_generate(lat, lng, target_km, ride_type, api_key, **kw):
        seen.update(kw)
        co = _line((lat, lng), 180, 8) + _line((lat, lng), 180, 8)[-2::-1]
        return [Candidate(coords=co, distance_km=16, ascent_m=0, paved_frac=1,
                          unpaved_frac=0, shape="loop")]

    monkeypatch.setattr(planner.engine, "generate_candidates", fake_generate)
    monkeypatch.setattr(planner.engine, "geocode",
                        lambda loc, near=None: (where[0], where[1], "My house"))
    monkeypatch.setattr(planner.engine, "get_wind",
                        lambda *a, **k: Wind(180, 8, 10, "2026-10-19T08:00"))
    c = _test_club()
    c.library = [{"name": "Classic", "start": "a", "km": 16.0, "loop": False,
                  "coords": [list(p) for p in _line(START, 270, 8)], "eles": [],
                  "names": []}]
    r = planner.plan_routes("my house", 10, club=c, club_start="own", api_key="k",
                            fast_roads=False, corrections=False, wind_exposure=False)
    assert r.location_label == "My house"
    assert "club loop" not in seen["shapes"] and seen["club_exits"] is None
    assert all(x.shape != "club route" for x in r.ranked)   # club routes start elsewhere
    assert any("club roads: this start is in town" in n for n in r.notes) == in_town

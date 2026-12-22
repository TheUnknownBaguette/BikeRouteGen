"""Offline tests for fitting a workout onto a route the rider already has
(existing.py, planner.fit_route, the fit_workout_to_route tool).

The fixture is Ride with GPS route 58028075 (36 mi from CBC, south to Pesotum), cut
down to its track, cue sheet and name. The wind is made up.
"""
import json
from pathlib import Path

import pytest

import mcp_server
import webapp
from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import (NORTH_WIND, START, TEMPO_2X12, _out_back, _stub_planner,
                                _zigzag_loop)
from windroute import cues, existing, planner, render, rwgps
from windroute.geometry import _destination
from windroute.models import Candidate, Wind

FIXTURE = Path(__file__).parent / "fixtures" / "rwgps_58028075.json"
SOUTH = Wind(180.0, 12.0, 18.0, "2026-12-22T10:00")
LINK = "https://ridewithgps.com/routes/58028075"


def _route():
    return existing.from_rwgps(json.loads(FIXTURE.read_text(encoding="utf-8"))["route"])


def _fit(route, monkeypatch, wind=SOUTH, workout=TEMPO_2X12):
    monkeypatch.setattr(planner.engine, "get_wind", lambda *a, **k: wind)
    return planner.fit_route(route, "2026-12-22 10:00", workout=workout, fast_roads=False,
                             wind_exposure=False)


def test_pesotum_route_puts_both_tempos_on_the_long_southbound_roads(monkeypatch):
    res = _fit(_route(), monkeypatch)
    a, b = res.options[0].candidate.workout_fit.placements
    assert a.road == "South Race Street" and 6 <= a.start_km and a.end_km <= 13
    assert b.road == "County Road 1000 East" and 23.7 <= b.start_km and b.end_km <= 31
    assert a.direction == b.direction == "south" and a.headwind_mph > 11
    assert res.options[0].headline == "As planned"
    assert res.options[1].headline == "Ridden in reverse"
    assert res.reverse["possible"] and res.reverse["workout_better"] is False


def _straight_north_staircase_home():
    """24 km north on one road, home south with a turn every kilometre."""
    pts = [_destination(*START, 0, k * 0.5) for k in range(49)]
    names = ["Race St"] * 48
    p = pts[-1]
    for k in range(24):
        for head, km in ((90 if k % 2 else 270, 0.4), (180, 1.0)):
            p = _destination(*p, head, km)
            pts.append(p)
            names.append(f"Road {k}{head}")
    names.append(names[-1])
    return Candidate(coords=pts, distance_km=58.0, ascent_m=0, paved_frac=1,
                     unpaved_frac=0, road_names=names, label="Box")


def test_reverse_is_recommended_when_only_it_fits(monkeypatch):
    # south wind: the only straight headwind road is the one ridden north as given
    spec = {"efforts": TEMPO_2X12["efforts"][:1], "warmup_min": 15}
    c = _straight_north_staircase_home()
    res = _fit(c, monkeypatch, workout=spec)
    assert not res.options[0].candidate.workout_fit.fits         # and it stays option 0
    assert res.options[1].candidate.workout_fit.fits
    assert res.reverse["workout_better"] is True
    assert "only in reverse" in res.reverse["summary"]
    res = _fit(existing.reverse_of(c)[0], monkeypatch, workout=spec)
    assert "doesn't fit in reverse" in res.reverse["summary"]


def test_a_file_without_cues_still_breaks_efforts_at_corners(monkeypatch):
    zig = existing.from_file_text(render.gpx_text(_zigzag_loop().coords, "Zig"))
    assert zig.names_known is False and zig.eles is None and zig.label == "Zig"
    res = _fit(zig, monkeypatch, NORTH_WIND)
    assert not res.options[0].candidate.workout_fit.fits
    assert {"traffic", "climb"} <= res.unknown
    ok = existing.from_file_text(render.gpx_text(_out_back(30.0).coords, "Straight"))
    fit = _fit(ok, monkeypatch, NORTH_WIND).options[0].candidate.workout_fit
    assert fit.fits and [p.direction for p in fit.placements] == ["north", "north"]


def test_our_own_tcx_reads_back_with_its_roads_and_ignores_effort_markers():
    c = _route()
    marks = cues.make_cues(c.coords, c.road_names)
    marks.append({"lat": c.coords[90][0], "lng": c.coords[90][1], "km": 9.0, "road": "",
                  "type": "Generic", "name": "Tempo1 go", "text": "Tempo 1 start: 12 min"})
    marks.sort(key=lambda q: q["km"])
    back = existing.from_file_text(cues.tcx_bytes(c.coords, c.eles, marks, "x").decode())
    assert back.names_known and back.eles
    assert back.distance_km == pytest.approx(c.distance_km, abs=0.1)
    assert "South Race Street" in back.road_names and "County Road 1000 East" in back.road_names


def test_out_and_back_and_point_to_point_are_not_reversed():
    assert "same both ways" in existing.reverse_of(_out_back(10.0))[1]
    half = _out_back(10.0)
    half.coords = half.coords[:15]
    assert "different places" in existing.reverse_of(half)[1]


def test_bad_routes_and_links_are_refused_in_plain_words():
    assert existing.route_id(LINK + "?privacy_code=x") == 58028075
    assert existing.route_id("58028075") == 58028075
    for bad in ("https://evil.example/routes/12", "https://ridewithgps.com/trips/12", "x"):
        with pytest.raises(ValueError):
            existing.route_id(bad)
    for text in ("not xml", "<!DOCTYPE a><gpx/>", "<gpx></gpx>",
                 '<gpx><trkpt lat="999" lon="1"/><trkpt lat="1" lon="1"/></gpx>',
                 '<gpx><trkpt lat="a" lon="1"/></gpx>'):
        with pytest.raises(ValueError):
            existing.from_file_text(text)


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #
@pytest.fixture
def _tool(monkeypatch, tmp_path):
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(webapp, "_rwgps_config", lambda: ("k", "t", ""))
    monkeypatch.setattr(rwgps, "get_route", lambda k, t, rid, timeout=0: json.loads(
        FIXTURE.read_text(encoding="utf-8"))["route"])
    monkeypatch.setattr(planner.engine, "get_wind", lambda *a, **k: SOUTH)
    real = planner.fit_route
    monkeypatch.setattr(planner, "fit_route", lambda *a, **k: real(
        *a, **{**k, "fast_roads": False, "wind_exposure": False}))
    monkeypatch.setattr(mcp_server.windmod, "hourly_forecast", lambda *a, **k: [])


ARGS = {"start_time": "2026-12-22T10:00", "pace_mph": 17, "workout": TEMPO_2X12}


def test_tool_keeps_the_ride_with_gps_link_and_never_uploads(monkeypatch, _tool):
    def no_upload(*a, **k):
        raise AssertionError("the route is already on Ride with GPS")
    monkeypatch.setattr(webapp, "send_to_rwgps", no_upload)
    _, r = _run([INIT, _call("fit_workout_to_route", {**ARGS, "rwgps_url": LINK})])
    out = _result(r)
    assert out["status"] == "done", out
    assert out["start"] == "CBC (Campus Bike Center)"
    top = out["options"][0]
    assert top["workout_fits"] and top["workout_fit"] == "strong"
    assert [e["road"] for e in top["efforts"]] == ["South Race Street", "County Road 1000 East"]
    assert top["intervals_workout"].startswith("Route: " + LINK)
    assert top["busy_road_pct"] is None and top["gravel_pct"] == 0
    assert out["reverse"]["possible"] and len(json.dumps(out)) < 20000
    _, s = _run([INIT, _call("send_to_rwgps", {"plan_id": out["plan_id"]})])
    assert _result(s)["url"] == LINK


def test_tool_says_to_send_the_file_for_a_private_route(monkeypatch, _tool):
    def private(*a, **k):
        raise rwgps.RwgpsError("GET x -> HTTP 403: no")
    monkeypatch.setattr(rwgps, "get_route", private)
    _, r = _run([INIT, _call("fit_workout_to_route", {**ARGS, "rwgps_url": LINK})])
    out = _result(r)
    assert out["status"] == "error"
    assert "private" in out["error"] and "GPX or TCX" in out["error"]


def test_tool_takes_a_file_or_an_earlier_plan_but_only_one(monkeypatch, _tool):
    gpx = render.gpx_text(_out_back(30.0).coords, "Mine")
    _, a, b = _run([INIT, _call("fit_workout_to_route", {**ARGS, "gpx_text": gpx}),
                    _call("fit_workout_to_route", {**ARGS, "gpx_text": gpx,
                                                   "rwgps_url": LINK}, 3)])
    out = _result(a)
    assert out["status"] == "done" and out["options"][0]["name"] == "Mine"
    assert out["options"][0]["gravel_pct"] is None
    assert out["options"][0]["elevation_gain_ft"] is None
    assert "exactly one" in _result(b)["error"]

    _stub_planner(monkeypatch)
    _, p = _run([INIT, _call("plan_route", {**ARGS, "start": "CBC", "distance": 36})])
    plan = _result(p)
    before = json.dumps(plan["options"])
    one = {**TEMPO_2X12, "efforts": TEMPO_2X12["efforts"][:1]}
    _, f, g = _run([INIT, _call("fit_workout_to_route", {
        **ARGS, "plan_id": plan["plan_id"], "workout": one}),
        _call("get_plan", {"plan_id": plan["plan_id"]}, 3)])
    assert len(_result(f)["options"][0]["efforts"]) == 1
    assert json.dumps(_result(g)["options"]) == before          # the old plan is untouched

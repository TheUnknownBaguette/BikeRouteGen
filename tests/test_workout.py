"""Offline tests for workout-aware planning (windroute/workout.py).

Synthetic routes with hand-made road names and a hand-made wind, no network:
a straight N-S out-and-back in a north wind (both efforts fit on the way out), a
loop that turns every kilometre (nothing fits), a route too short for both efforts,
plus the Intervals.icu text (steps add up, every step line parses) and the planner
gate (no efforts = the ranking is exactly what it was).
"""
import datetime as dt
import re

import pytest

from windroute import engine, planner, workout
from windroute.geometry import _destination, _polyline_km
from windroute.models import Candidate, Wind

START = (40.104, -88.2402)
NORTH_WIND = Wind(direction_from_deg=0.0, speed_mph=12.0, gust_mph=18.0,
                  valid_time="2026-12-19T09:00")
TEMPO_2X12 = {"efforts": [
    {"label": "Tempo 1", "duration_min": 12, "target_pct_ftp": [78, 83],
     "prefer": "headwind", "cadence_rpm": 78},
    {"label": "Tempo 2", "duration_min": 12, "target_pct_ftp": [78, 83],
     "prefer": "headwind", "cadence_rpm": 78}],
    "warmup_min": 15, "min_gap_min": 8, "ftp_w": 221}

STEP_RE = re.compile(r"^- [A-Za-z][A-Za-z0-9 .'/&-]*? \d+(\.\d)?km \d+(-\d+)?%( \d+rpm)?$")


def _out_back(reach_km, out_name="Race St", back_name="Race St", step_km=0.5):
    n = int(reach_km / step_km)
    out = [START] + [_destination(*START, 0.0, step_km * i) for i in range(1, n + 1)]
    coords = out + out[-2::-1]
    names = [out_name] * n + [back_name] * (len(coords) - n)
    return Candidate(coords=coords, distance_km=_polyline_km(coords), ascent_m=0,
                     paved_frac=1, unpaved_frac=0, shape="out-and-back",
                     road_names=names)


def _zigzag_loop(side_km=1.0, legs=24):
    """A staircase out (N, E, N, E...) and back (S, W, S, W...): a turn every km."""
    pts, names, p = [START], [], START
    heads = [0, 90] * (legs // 4) + [180, 270] * (legs // 4)
    for k, h in enumerate(heads):
        for i in range(1, 5):
            pts.append(_destination(*p, h, side_km * i / 4))
            names.append(f"Road {k}")
        p = pts[-1]
    names.append(names[-1])
    return Candidate(coords=pts, distance_km=_polyline_km(pts), ascent_m=0,
                     paved_frac=1, unpaved_frac=0, shape="loop", road_names=names)


def _fit(c, spec=TEMPO_2X12, speed=17.0):
    return workout.fit_workout(c, NORTH_WIND, workout.parse_workout(spec), speed)


# --------------------------------------------------------------------------- #
# Window finder
# --------------------------------------------------------------------------- #
def test_out_and_back_in_north_wind_puts_both_efforts_heading_north():
    c = _out_back(30.0)
    fit = _fit(c)
    assert fit.fits, fit.note
    a, b = fit.placements
    assert a.direction == b.direction == "north"
    assert a.headwind_mph > 10 and b.headwind_mph > 10          # straight into it
    assert a.start_min >= 15                                     # after the warm-up
    assert b.start_min - a.end_min >= 8 - 0.01                   # the gap
    assert a.end_km <= 30.0 and b.end_km <= 30.0                 # before the turnaround
    assert a.road == "Race St" and a.label == "Tempo 1"


def test_loop_with_a_turn_every_km_fits_nothing_and_says_why():
    fit = _fit(_zigzag_loop())
    assert not fit.fits
    assert "straight headwind stretch of 12+ min" in fit.note


def test_route_too_short_for_both_efforts():
    fit = _fit(_out_back(13.0))
    assert not fit.fits
    assert fit.note == "only one straight headwind stretch of 12+ min"


def test_any_preference_accepts_a_tailwind_stretch():
    # 'headwind' rejects the tailwind return; 'any' doesn't care which way
    c = _out_back(15.0)
    spec = {"efforts": [{"label": "Z3", "duration_min": 10, "target_pct_ftp": [76, 80],
                         "prefer": "any"}], "warmup_min": 45}
    fit = _fit(c, spec)
    assert fit.fits and fit.placements[0].direction == "south"


def test_efforts_keep_their_order_and_labels():
    fit = _fit(_out_back(30.0))
    assert [p.label for p in fit.placements] == ["Tempo 1", "Tempo 2"]
    assert fit.placements[0].end_km < fit.placements[1].start_km


def test_bad_workout_input_is_rejected():
    with pytest.raises(ValueError):
        workout.parse_workout({"efforts": [{"duration_min": 12, "prefer": "downhill"}]})
    with pytest.raises(ValueError):
        workout.parse_workout({"efforts": [{"label": "x"}]})


# --------------------------------------------------------------------------- #
# Ranking
# --------------------------------------------------------------------------- #
def test_route_that_fits_beats_a_higher_scoring_one_that_doesnt():
    fits, misses = _out_back(30.0), _zigzag_loop()
    fits.total_score, misses.total_score = 0.1, 5.0
    ranked = workout.apply_workout([misses, fits], NORTH_WIND,
                                   workout.parse_workout(TEMPO_2X12), 17.0)
    assert ranked[0] is fits and ranked[0].workout_fit.fits
    assert not ranked[1].workout_fit.fits


def test_no_efforts_leaves_the_ranking_untouched():
    a, b = _out_back(30.0), _zigzag_loop()
    ranked = [a, b]
    out = workout.apply_workout(ranked, NORTH_WIND, workout.parse_workout({"efforts": []}),
                                17.0)
    assert out is ranked and a.workout_fit is None


# --------------------------------------------------------------------------- #
# Intervals.icu text
# --------------------------------------------------------------------------- #
def _text(c, spec=TEMPO_2X12):
    wk = workout.parse_workout(spec)
    c.workout_fit = workout.fit_workout(c, NORTH_WIND, wk, 17.0)
    return workout.intervals_text(c, NORTH_WIND, wk, 17.0, route_name="Test route",
                                  start_name="CBC")


def _steps(text):
    return [ln for ln in text.splitlines() if ln.startswith("-")]


@pytest.mark.parametrize("spec", [TEMPO_2X12, {"efforts": []}])
def test_workout_text_steps_add_up_and_parse(spec):
    c = _out_back(30.0)
    text = _text(c, spec)
    steps = _steps(text)
    assert steps, text
    for ln in steps:
        assert STEP_RE.match(ln), ln
        assert "FTP" not in ln and "W)" not in ln
    total = sum(float(re.search(r" (\d+(?:\.\d)?)km ", ln).group(1)) for ln in steps)
    assert abs(total - _polyline_km(c.coords)) <= 0.1
    assert steps[-1] == "- Cooldown 3km 50%"
    if not spec["efforts"]:                 # Z2: one plain endurance step, no road name
        assert re.match(r"^- Endurance \d+(\.\d)?km 65-72%$", steps[-2]), steps


def test_workout_text_matches_the_owner_style():
    text = _text(_out_back(30.0))
    steps = _steps(text)
    assert steps[0].startswith("- Warmup ") and steps[0].endswith(" 63-70%")
    assert steps[1].startswith("- Tempo Race St ") and steps[1].endswith(" 78-83% 78rpm")
    assert steps[2].startswith("- Easy via Race St ") and steps[2].endswith(" 60-68%")
    assert steps[3].startswith("- Tempo Race St ")
    assert steps[4].startswith("- Endurance Home Race St ") and steps[4].endswith(" 65-72%")
    assert "Tempo 1: north on Race St (~km" in text
    assert text.startswith("Route: Test route from CBC.")


def test_header_carries_no_step_like_tokens():
    c = _out_back(30.0)
    wk = workout.parse_workout(TEMPO_2X12)
    c.workout_fit = workout.fit_workout(c, NORTH_WIND, wk, 17.0)
    text = workout.intervals_text(c, NORTH_WIND, wk, 17.0,
                                  route_name="Dec 19 · 33.4 mi lollipop · Top pick 3x",
                                  start_name="CBC")
    head = text.split("\n\n")[0]
    assert head.startswith("Route: Dec 19 lollipop Top pick from CBC.")
    assert not re.search(r"\d+(\.\d+)? ?(mi|km)\b|\b\d+x\b", head)


def test_road_names_that_look_like_targets_are_cleaned():
    assert workout.clean_name("CR 900N") == "CR 900N"
    assert workout.clean_name("County Road 1200 East") == "CR 1200E"
    assert workout.clean_name("County Road 300 N") == "CR 300N"
    assert workout.clean_name("US 45") == "US 45"
    assert workout.clean_name("5km Rd") == "Rd"
    assert workout.clean_name("Old 90% Trail (east)") == "Old Trail east"
    c = _out_back(30.0, out_name="US 45", back_name="3x Hill 20m Rd")
    for ln in _steps(_text(c)):
        assert STEP_RE.match(ln), ln
        assert " 3x" not in ln and " 20m " not in ln


def test_effort_course_points_go_into_the_tcx_in_order():
    from windroute import cues
    c = _out_back(30.0)
    wk = workout.parse_workout(TEMPO_2X12)
    c.workout_fit = workout.fit_workout(c, NORTH_WIND, wk, 17.0)
    pts = workout.merged_cues(c, c.workout_fit, wk)
    kms = [q["km"] for q in pts]
    assert kms == sorted(kms)
    names = [q.get("name") for q in pts if q.get("name")]
    assert names == ["Tempo1 go", "Tempo1 end", "Tempo2 go", "Tempo2 end"]
    xml = cues.tcx_bytes(c.coords, None, pts).decode()
    assert "<Name>Tempo1 go</Name>" in xml and "Tempo 1 start: 12 min 78-83%" in xml


def test_gpx_waypoints_are_optional():
    from windroute import render
    plain = render.gpx_text([(1.0, 2.0), (1.1, 2.1)], "x")
    assert "<wpt" not in plain
    with_wp = render.gpx_text([(1.0, 2.0)], "x", [(1.0, 2.0, "Tempo 1 start", "go")])
    assert '<wpt lat="1.000000" lon="2.000000"><name>Tempo 1 start</name>' in with_wp


# --------------------------------------------------------------------------- #
# Planner gate: no efforts = exactly today's ranking
# --------------------------------------------------------------------------- #
def _stub_planner(monkeypatch):
    def cands():
        out = [_zigzag_loop(), _out_back(30.0), _out_back(10.0)]
        for k, c in enumerate(out):
            c.ascent_m = k
        return out
    monkeypatch.setattr(planner.engine, "geocode", lambda loc, near=None: (*START, "CBC"))
    monkeypatch.setattr(planner.engine, "get_wind", lambda *a, **k: NORTH_WIND)
    monkeypatch.setattr(planner.engine, "generate_candidates", lambda *a, **k: cands())


def _plan(**kw):
    return planner.plan_routes("40.104,-88.2402", 36, start="2026-12-19 09:00",
                               fast_roads=False, service_roads=False,
                               wind_exposure=False, corrections=False, **kw)


def test_planner_without_efforts_ranks_exactly_as_before(monkeypatch):
    _stub_planner(monkeypatch)
    base = [(c.ascent_m, c.total_score) for c in _plan().ranked]
    assert [(c.ascent_m, c.total_score) for c in _plan(workout=None).ranked] == base
    assert [(c.ascent_m, c.total_score)
            for c in _plan(workout={"efforts": []}).ranked] == base


def test_planner_with_efforts_puts_fitting_routes_first(monkeypatch):
    _stub_planner(monkeypatch)
    res = _plan(workout=TEMPO_2X12)
    assert res.ranked[0].workout_fit.fits
    assert res.options[0].candidate.workout_fit.fits
    assert any(n.startswith("workout: 1 of 3 routes fit") for n in res.notes)
    assert res.workout is not None and res.speed_mph == pytest.approx(17.0)

"""Offline tests for road lookups that come in after the plan (OpenStreetMap is slow)."""
import json
import logging
import time

import pytest

from tests.test_mcp import INIT, _call, _result, _run
from tests.test_workout import START, TEMPO_2X12, _stub_planner
import mcp_server
import webapp
from windroute import planner, surface
from windroute.geometry import _destination


class Speeds:
    """A speed-limit read that finds every road fast."""
    def covers(self, coords):
        return True

    def kind(self, p, name):
        return surface.RoadKind(fast=True)


def _stops(km):
    tiles = {}
    la, lo = _destination(*START, 0.0, km)
    for run in surface._tiles_for_runs([[_destination(*START, 0.0, k / 4)
                                         for k in range(130)]]):
        tiles[run] = ([], [])
    tiles[next(iter(surface._tiles_for_runs([[(la, lo), (la, lo)]])))] = (
        [(la, lo, "stop sign")], [])
    return surface.Hazards(tiles)


@pytest.fixture
def osm(monkeypatch, tmp_path):
    """OpenStreetMap down for the first `down` reads of each kind; then it answers."""
    _stub_planner(monkeypatch)
    state = {"down": 1, "traffic": 0, "stops": 0}

    def down():
        raise RuntimeError("not in memory")

    def read(name, value):
        def go(*a, **k):
            state[name] += 1
            if state[name] <= state["down"]:
                raise RuntimeError("no Overpass endpoint available")
            return value() if callable(value) else value
        return go
    monkeypatch.setattr(surface, "fast_roads_near", read("traffic", Speeds()))
    monkeypatch.setattr(surface, "fast_roads_for", lambda lines, deadline_s=60:
                        surface.cached_fast_roads() if deadline_s else down())
    monkeypatch.setattr(surface, "cached_fast_roads", read("traffic", Speeds()))
    monkeypatch.setattr(surface, "hazards_for", read("stops", lambda: _stops(8.0)))
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(planner, "LATE_WAITS_S", (0.0, 0.3))
    real = planner.plan_routes
    monkeypatch.setattr(mcp_server.planner, "plan_routes", lambda *a, **k: real(
        *a, **{**k, "service_roads": False, "wind_exposure": False, "corrections": False}))
    return state


ARGS = {"start": f"{START[0]},{START[1]}", "start_time": "2026-12-19T09:00", "distance": 36,
        "workout": TEMPO_2X12}


def _get_plan(plan_id):
    return _result(_run([INIT, _call("get_plan", {"plan_id": plan_id})])[1])


def _wait(plan_id, state):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        out = _get_plan(plan_id)
        if state not in out["road_checks"].values():
            return out
        time.sleep(0.1)
    raise AssertionError(out["road_checks"])


def test_get_plan_fills_in_checks_that_came_late(osm):
    osm["down"] = 2                             # the plan's own read and the first retry
    first = _result(_run([INIT, _call("plan_route", ARGS)])[1])
    assert first["road_checks"]["speed_limits"] == "loading"
    assert first["road_checks"]["stops_lights_rail"] == "loading"
    assert "get_plan" in first["road_checks"]["message"]
    assert not any("next plan" in n for n in first["notes"])
    assert all(e["road_quality"] == "unknown" for e in first["options"][0]["efforts"])
    late = _wait(first["plan_id"], "loading")
    assert late["road_checks"]["speed_limits"] == "loaded_late"
    assert late["road_checks"]["stops_lights_rail"] == "loaded_late"
    top, was = late["options"][0], first["options"][0]
    assert top["busy_road_pct"] > 90 and was["busy_road_pct"] == 0
    assert any("busy road" in e["road_note"] for e in top["efforts"])
    keep = ("name", "distance_km", "est_time", "intervals_workout")
    assert [top[k] for k in keep] == [was[k] for k in keep]         # same route and steps
    assert any("came in after" in n for n in late["notes"])
    assert not any("still loading" in n or "couldn't check" in n for n in late["notes"])


def test_giving_up_says_unknown_and_promises_nothing(osm):
    osm["down"] = 99
    first = _result(_run([INIT, _call("plan_route", ARGS)])[1])
    late = _wait(first["plan_id"], "loading")
    assert late["road_checks"]["speed_limits"] == "failed"
    assert "cached" not in json.dumps(late["road_checks"]) and "next plan" not in str(late)
    said = [n for n in late["notes"] if n.startswith("traffic:")]
    assert len(said) == 1 and "couldn't be loaded" in said[0]            # agrees with failed
    said = [n for n in first["notes"] if n.startswith("traffic:")]
    assert len(said) == 1 and "still loading" in said[0]                 # and with loading


def test_everything_in_time_needs_no_message(osm):
    osm["down"] = 0
    out = _result(_run([INIT, _call("plan_route", ARGS)])[1])
    assert out["road_checks"] == {"speed_limits": "loaded", "stops_lights_rail": "loaded"}


def test_an_uploaded_link_survives_the_update(osm, monkeypatch):
    osm["down"] = 2
    monkeypatch.setattr(webapp, "_rwgps_config", lambda: ("k", "t"))
    monkeypatch.setattr(webapp, "send_to_rwgps",
                        lambda *a, **k: {"url": "https://ridewithgps.com/routes/123"})
    first = _result(_run([INIT, _call("plan_route", ARGS)])[1])
    _run([INIT, _call("send_to_rwgps", {"plan_id": first["plan_id"], "option": 0})])
    late = _wait(first["plan_id"], "loading")
    assert "ridewithgps.com/routes/123" in late["options"][0]["intervals_workout"]


def test_a_plan_from_before_a_restart_never_says_loading(monkeypatch):
    rec = {"options": [], "summary": {"road_checks": {
        "speed_limits": "loading", "message": mcp_server.CHECKS_LOADING}}}
    monkeypatch.setattr(mcp_server.store, "get", lambda k: rec)
    got = mcp_server.get_plan("0123abcd")["road_checks"]
    assert got == {"speed_limits": "failed", "message": mcp_server.CHECKS_FAILED}


def test_lookups_log_their_time_and_why_they_failed(caplog, monkeypatch):
    monkeypatch.setattr(logging.getLogger("windroute.lookups"), "propagate", True)
    tries = []

    def flaky():
        tries.append(1)
        if len(tries) == 1:
            raise TimeoutError("no answer")
        return "data"
    got = []
    with caplog.at_level(logging.INFO, logger="windroute.lookups"):
        planner._keep_trying({"traffic": flaky}, (0, 0),
                             lambda *a: got.append(a)).join(5)
    assert got == [({"traffic": "data"}, set())]
    text = caplog.text
    assert "lookup traffic failed after 0.0 s (try 1 of 2): TimeoutError: no answer" in text
    assert "lookup traffic loaded in 0.0 s (try 2)" in text


def test_saved_starts_are_preloaded_once_per_area(monkeypatch, caplog):
    seen = []
    monkeypatch.setattr(planner, "PRELOAD_WAITS_S", (0,))
    monkeypatch.setattr(surface, "fast_roads_near", lambda lat, lng, km: seen.append(km))
    near = _destination(*START, 0.0, 4.0)
    far = _destination(*START, 0.0, 120.0)
    monkeypatch.setattr(mcp_server, "saved_starts", lambda: [
        {"lat": p[0], "lng": p[1]} for p in (START, near, far)])
    monkeypatch.setattr(logging.getLogger("windroute.lookups"), "propagate", True)
    with caplog.at_level(logging.INFO, logger="windroute.lookups"):
        mcp_server.preload_starts().join(5)
    assert len(seen) == 2 and seen[0] == pytest.approx(29, abs=.1)     # reach + 4 km
    assert str(START[0]) not in caplog.text                            # no addresses logged

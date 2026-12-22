"""Offline tests from the Dec 22 ranking fix: a refused routing call must not cost the best
route, light wind counts less, and a maze loses to a simpler route."""
import threading

import pytest
import requests

from tests.test_ors_access import _Resp
from tests.test_workout import START, _out_back, _plan, _stub_planner
from windroute import planner, routing, scoring
from windroute.models import Wind


class Clock:
    """time.monotonic / time.sleep that only move when slept on."""
    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.lock = threading.Lock()
        monkeypatch.setattr(routing.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(routing.time, "sleep", self.sleep)

    def sleep(self, s):
        with self.lock:
            self.now += s


def _answer(pts):
    line = [[lo, la, 200.0] for lo, la in pts]
    return _Resp(200, {"features": [{"geometry": {"coordinates": line}, "properties": {
        "summary": {"distance": 16000.0}}}]})


PTS = [[-88.24, 40.10], [-88.24, 40.20]]


def _leg(k=0):
    return routing._ors_directions("key", "p", [PTS[0], [-88.24, 40.20 + k / 1000]], 5)


@pytest.fixture
def ors(monkeypatch):
    """Allows `limit` calls a minute, like the real service (none before `other`: the key is
    in use elsewhere); the times of the calls it answered."""
    clock, sent = Clock(monkeypatch), []
    state = {"limit": 30, "refused": 0, "other": 0.0}

    def post(url, json=None, **k):
        if clock.now < state["other"] or sum(
                clock.now - t < 60 for t in sent) >= state["limit"]:
            state["refused"] += 1
            return _Resp(429, {"error": "Rate Limit Exceeded"})
        sent.append(clock.now)
        return _answer(json["coordinates"])
    monkeypatch.setattr(routing.requests, "post", post)
    return clock, sent, state


def test_calls_past_the_minutes_limit_wait_instead_of_being_refused(ors):
    clock, sent, state = ors
    t0 = clock.now
    for k in range(57):                         # what the two live plans asked for together
        _leg(k)
    assert state["refused"] == 0 and len(sent) == 57
    assert 50 <= clock.now - t0 <= 130          # waited, didn't fail


def test_a_refused_call_asks_again_but_not_forever(ors):
    clock, sent, state = ors
    state["limit"] = 0
    t0 = clock.now
    with pytest.raises(requests.HTTPError):
        _leg()
    assert 5 <= state["refused"] <= 20 and clock.now - t0 <= routing.ORS_MAX_WAIT_S + 1
    state["limit"] = 99
    assert _leg().dist_km == 16.0               # a failure isn't remembered


def test_a_minute_of_refusals_is_waited_out_with_few_tests(ors):
    clock, sent, state = ors
    state["other"] = clock.now + 58             # used up by something else just before
    out = []
    ts = [threading.Thread(target=lambda k=k: out.append(_leg(k))) for k in range(6)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert len(out) == 6                        # live, all of these were dropped at 45 s
    assert state["refused"] <= 25               # one test at a time, not all six


def test_no_call_waits_past_its_plans_deadline(ors):
    clock, sent, state = ors
    state["other"] = clock.now + 500
    t0 = clock.now
    token = routing.ors_deadline.set(t0 + 20)
    try:
        for k in range(3):                      # the later ones try once and give up
            with pytest.raises(requests.HTTPError):
                _leg(k)
    finally:
        routing.ors_deadline.reset(token)
    assert clock.now - t0 <= 21


def test_a_plans_deadline_ends_with_it(monkeypatch):
    _stub_planner(monkeypatch)
    seen = []

    def gen(*args, **k):
        seen.append(routing.ors_deadline.get())
        return [_out_back(29.0)]
    monkeypatch.setattr(planner.engine, "generate_candidates", gen)
    _plan()
    assert seen[0] is not None and routing.ors_deadline.get() is None


def test_the_same_call_is_answered_from_memory(ors):
    _, sent, _ = ors
    a, b = _leg(), _leg()
    assert len(sent) == 1 and a == b
    a.coords.append("x")
    assert "x" not in _leg().coords             # each caller has its own copy


def test_two_plans_asking_at_once_share_one_call(monkeypatch):
    gate, calls = threading.Event(), []

    def slow(*a, json=None, **k):
        calls.append(1)
        gate.wait(5)
        return _answer(json["coordinates"])
    monkeypatch.setattr(routing.requests, "post", slow)
    out = []
    ts = [threading.Thread(target=lambda: out.append(_leg())) for _ in range(2)]
    [t.start() for t in ts]
    gate.set()
    [t.join(5) for t in ts]
    assert len(calls) == 1 and len(out) == 2 and out[0] == out[1]


def test_a_route_that_could_not_be_fetched_is_mentioned(monkeypatch):
    _stub_planner(monkeypatch)

    def gen(*a, lost=None, **k):
        lost.append("lollipop")
        return [_out_back(29.0)]
    monkeypatch.setattr(planner.engine, "generate_candidates", gen)
    assert any("too busy to send 1 of the routes" in n for n in _plan().notes)


def test_a_dropped_route_is_reported_and_logged(monkeypatch, caplog):
    def post(url, json=None, **k):
        raise requests.Timeout("slow")
    monkeypatch.setattr(routing.requests, "post", post)
    lost = []
    with pytest.raises(RuntimeError):
        routing.generate_candidates(*START, 40, "road", "k", n=2, lost=lost)
    assert lost == ["loop", "loop"]


def _wind(mph):
    return Wind(direction_from_deg=0.0, speed_mph=mph, gust_mph=mph,
                valid_time="2026-12-27T13:00")


def test_light_wind_counts_less_and_turns_and_busy_roads_more():
    calm = [scoring.calmness(_wind(m), *START, 2.0) for m in (3, 6, 8, 9, 20)]
    assert calm[:2] == [1, 1] and 0 < calm[2] < 1 and calm[3:] == [0, 0]
    w = scoring.weights_for(None, "road")
    assert scoring.for_light_wind(w, 0.0) is w                 # a windy day: as before
    light = scoring.for_light_wind(w, 1.0)
    assert 0 < light.w_wind < w.w_wind                         # less, never nothing
    for k in ("w_turn", "w_busy", "w_poor", "w_fast", "w_state", "w_national"):
        assert getattr(light, k) > getattr(w, k)
    unknown = Wind(direction_from_deg=0, speed_mph=0, gust_mph=0, valid_time="", known=False)
    assert scoring.calmness(unknown, *START, 2.0) == 0


def _ranked(monkeypatch, *routes):
    """Plan with routes of (reach km, turns, path share); turns are set, not drawn."""
    _stub_planner(monkeypatch)
    made = []
    for km, turns, path in routes:
        c = _out_back(km)
        c.path_frac, c.want = path, turns
        made.append(c)
    real = scoring.make_cues

    def cues(coords, names):
        c = next((c for c in made if c.coords is coords), None)
        return [{"type": "Left"}] * c.want if c else real(coords, names)
    monkeypatch.setattr(scoring, "make_cues", cues)
    monkeypatch.setattr(planner.engine, "generate_candidates", lambda *a, **k: list(made))
    return _plan(max_path_pct=15)


def test_a_maze_loses_to_a_simpler_route_and_is_the_last_alternative(monkeypatch):
    res = _ranked(monkeypatch, (29.0, 75, .05), (27.0, 41, .13), (25.0, 38, .10),
                  (22.0, 30, .10))
    assert all(o.candidate.turns < 75 for o in res.options)
    maze = next(c for c in res.ranked if c.turns == 75)
    assert res.ranked[-1] is maze and maze.twisty_cost > 0.5


def test_many_turns_cost_nothing_extra_when_there_is_nothing_simpler(monkeypatch):
    res = _ranked(monkeypatch, (29.0, 75, .05), (27.0, 41, .39))       # simple, but all path
    assert {c.twisty_cost for c in res.ranked} == {0}

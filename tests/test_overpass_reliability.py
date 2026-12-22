"""Offline tests: Overpass mirror health, hedging, partial answers, in-flight joining,
and the plan form's /prefetch.

No network: surface._post_overpass (one mirror request) is stubbed.
"""
import threading
import time

import pytest
import requests

from windroute import planner, surface

A, B, C, D = surface.OVERPASS_MIRRORS


def _stub(behaviour):
    """behaviour: url -> callable(query, wait) returning elements or raising."""
    saved = surface._post_overpass
    surface._post_overpass = lambda url, query, wait: behaviour[url](query, wait)
    surface._mirror_failed.clear()
    return lambda: (setattr(surface, "_post_overpass", saved), surface._mirror_failed.clear())


def _fail(*a):
    raise requests.Timeout("slow")


def _ok(tag):
    return lambda *a: [{"id": tag}]


def _slow(tag, s):
    def f(*a):
        time.sleep(s)
        return [{"id": tag}]
    return f


def test_partial_answer_is_a_failure_not_an_empty_result():
    saved = surface.requests.post

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"elements": [], "remark": "runtime error: Query timed out in \"query\""}
    surface.requests.post = lambda *a, **k: Resp()
    try:
        surface._post_overpass(A, "q", 5)
        raise AssertionError("a timed-out query must not count as an empty answer")
    except surface.OverpassIncomplete:
        pass
    finally:
        surface.requests.post = saved


def test_failed_mirror_goes_to_the_back_of_the_line():
    restore = _stub({A: _fail, B: _ok("b"), C: _ok("c"), D: _ok("d")})
    try:
        assert surface.overpass_json("q", 5) == [{"id": "b"}]
        assert surface._mirror_order() == [B, C, D, A]       # A just failed: tried last
    finally:
        restore()


def test_hedge_takes_the_first_mirror_to_answer():
    restore = _stub({A: _slow("a", 2.0), B: _ok("b"), C: _ok("c"), D: _ok("d")})
    t = time.monotonic()
    try:
        got = surface.overpass_json("q", 5, hedge_s=0.2)
    finally:
        restore()
    assert got == [{"id": "b"}] and time.monotonic() - t < 1.5


def test_without_hedge_mirrors_are_asked_one_at_a_time():
    asked = []

    def rec(tag):
        def f(*a):
            asked.append(tag)
            time.sleep(0.3)
            return [{"id": tag}]
        return f
    restore = _stub({A: rec("a"), B: rec("b"), C: rec("c"), D: rec("d")})
    try:
        assert surface.overpass_json("q", 5) == [{"id": "a"}]
    finally:
        restore()
    assert asked == ["a"]


def test_every_mirror_failing_raises():
    restore = _stub({A: _fail, B: _fail, C: _fail, D: _fail})
    try:
        surface.overpass_json("q", 5, hedge_s=0.1)
        raise AssertionError("should have raised")
    except requests.Timeout:
        pass
    finally:
        restore()


def test_a_second_lookup_joins_the_one_already_running():
    calls = []
    gate = threading.Event()

    def slow_build(self, s, w, n, e, timeout=0, deadline_s=30):
        calls.append(1)
        gate.wait(5)
        self.bbox = (s, w, n, e)
        return self
    saved = surface.FastRoads.build_bbox
    surface.FastRoads.build_bbox = slow_build
    surface.clear_fast_cache()
    out = []
    try:
        first = threading.Thread(target=lambda: out.append(
            surface.fast_roads_near(41.5, -87.9, 10)))
        first.start()
        time.sleep(0.2)
        second = threading.Thread(target=lambda: out.append(
            surface.fast_roads_near(41.5, -87.9, 8)))         # inside the same area
        second.start()
        time.sleep(0.2)
        gate.set()
        first.join(5)
        second.join(5)
    finally:
        surface.FastRoads.build_bbox = saved
        surface.clear_fast_cache()
    assert len(out) == 2 and len(calls) == max(len(o.tiles) for o in out)   # each tile once


def test_prefetch_endpoint_starts_the_lookup():
    import webapp
    started = []
    saved = planner.prefetch_area
    planner.prefetch_area = (lambda lat, lng, km, exact=False:
                             started.append((lat, lng, km, exact)))
    try:
        client = webapp.app.test_client()
        ok = client.post("/prefetch", json={"lat": 40.11, "lng": -88.24, "km": 56})
        picked = client.post("/prefetch", json={"lat": 40.1, "lng": -88.2, "km": 56,
                                                "exact": True})
        bad = client.post("/prefetch", json={"lat": "x"})
    finally:
        planner.prefetch_area = saved
    assert ok.status_code == 202 and picked.status_code == 202
    assert started == [(40.11, -88.24, 56.0, False), (40.1, -88.2, 56.0, True)]
    assert bad.status_code == 400


class _Resp:
    def __init__(self, body=None, text=""):
        self.body, self.text = body, text

    def raise_for_status(self):
        pass

    def json(self):
        if self.body is None:
            raise ValueError("Expecting value")
        return self.body


def _post_returns(resp):
    saved = surface.requests.post
    surface.requests.post = lambda *a, **k: resp
    return lambda: setattr(surface.requests, "post", saved)


def test_an_html_error_page_is_a_failure_with_its_message():
    page = ("<html><body><p><strong>Error</strong>: runtime error: open64: 2 No such "
            "file or directory /opt/osm/db//osm3s_osm_base</p></body></html>")
    restore = _post_returns(_Resp(text=page))
    try:
        surface._post_overpass(A, "q", 5)
        raise AssertionError("an error page must not count as an answer")
    except surface.OverpassIncomplete as exc:
        assert "No such file or directory" in str(exc)
    finally:
        restore()


def test_json_without_elements_is_a_failure():
    restore = _post_returns(_Resp(body={"version": 0.6}))
    try:
        surface._post_overpass(A, "q", 5)
        raise AssertionError("no elements list must not count as an empty answer")
    except surface.OverpassIncomplete:
        pass
    finally:
        restore()


def _busy_then_ok(tag, busy_times):
    calls = []

    def f(*a):
        calls.append(1)
        if len(calls) <= busy_times:
            raise requests.HTTPError("429 Too Many Requests")
        return [{"id": tag}]
    return f


def test_a_deadline_read_tries_every_mirror_again_after_a_pause():
    restore = _stub({A: _fail, B: _fail, C: _busy_then_ok("c", 1), D: _fail})
    saved = surface.RETRY_PAUSE_S
    surface.RETRY_PAUSE_S = 0.05
    try:
        assert surface.overpass_json("q", 5, deadline_s=10, hedge_s=0.5) == [{"id": "c"}]
    finally:
        surface.RETRY_PAUSE_S = saved
        restore()


def test_no_second_round_without_a_deadline_or_time_left():
    for kw in ({}, {"deadline_s": 3.0}):               # heavy read / too little time
        restore = _stub({A: _fail, B: _fail, C: _busy_then_ok("c", 1), D: _fail})
        try:
            surface.overpass_json("q", 5, **kw)
            raise AssertionError("should have raised")
        except requests.RequestException:
            pass
        finally:
            restore()


def test_a_mirror_that_loses_a_hedge_goes_to_the_back_of_the_line():
    restore = _stub({A: _slow("a", 1.0), B: _ok("b"), C: _ok("c"), D: _ok("d")})
    try:
        assert surface.overpass_json("q", 5, hedge_s=0.1) == [{"id": "b"}]
        assert surface._mirror_order() == [B, C, D, A]
    finally:
        restore()


def test_a_mirror_asked_after_the_winner_keeps_its_place():
    restore = _stub({A: _slow("a", 0.3), B: _slow("b", 2.0), C: _ok("c"), D: _ok("d")})
    try:
        assert surface.overpass_json("q", 5, hedge_s=0.2) == [{"id": "a"}]
        assert surface._mirror_order() == [A, B, C, D]
    finally:
        restore()


def _bad_query(*a):
    resp = requests.Response()
    resp.status_code = 400
    raise requests.HTTPError("400 Bad Request", response=resp)


def test_the_log_tells_an_outage_from_a_bug(caplog):
    for behaviour, word in ((_fail, "OUTAGE"), (_bad_query, "BUG")):
        restore = _stub({A: behaviour, B: _fail, C: _fail, D: _fail})
        caplog.clear()
        try:
            with caplog.at_level("WARNING", logger="windroute.overpass"):
                surface.overpass_json("q", 5, deadline_s=3.0)
            raise AssertionError("should have raised")
        except requests.RequestException:
            pass
        finally:
            restore()
        text = " ".join(r.getMessage() for r in caplog.records)
        assert word in text and ({"OUTAGE", "BUG"} - {word}).pop() not in text


OOM = {"elements": [], "remark": 'runtime error: Query ran out of memory in "query" at line 1. '
                                 "It would need at least 32 MB of RAM to continue."}


class _Answer:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def _box(query):
    import re
    return tuple(float(v) for v in re.search(r"\(([-\d.]+),([-\d.]+),([-\d.]+),([-\d.]+)\);",
                                             query).groups())


@pytest.fixture
def server(monkeypatch):
    """One mirror that answers `answer(box)`; the boxes asked, in order."""
    asked, state = [], {"answer": lambda box: {"elements": []}}

    def post(url, data=None, timeout=None, headers=None):
        assert url == A, "a sick mirror was asked"
        asked.append(_box(data["data"]))
        got = state["answer"](asked[-1])
        if isinstance(got, Exception):
            raise got
        return _Answer(got)
    monkeypatch.setattr(surface.requests, "post", post)
    monkeypatch.setattr(surface, "OVERPASS_MIRRORS", (A,))
    monkeypatch.setattr(surface, "RETRY_PAUSE_S", 0)
    surface._mirror_failed.clear()
    surface.clear_fast_cache()
    yield asked, state
    surface._mirror_failed.clear()
    surface.clear_fast_cache()


def test_too_big_for_one_query_isnt_the_mirrors_fault(server, monkeypatch):
    asked, state = server
    monkeypatch.setattr(surface, "OVERPASS_MIRRORS", (A, B))        # B would fail the test
    state["answer"] = lambda box: OOM
    with pytest.raises(surface.OverpassTooBig):
        surface.overpass_json("way(41.0,-88.0,41.2,-87.8);", 5, deadline_s=20)
    assert len(asked) == 1 and surface._mirror_order() == [A, B]


def test_a_dense_area_is_read_in_quarters(server):
    asked, state = server
    road = {"tags": {"highway": "primary", "ref": "US 30", "maxspeed": "55 mph"},
            "geometry": [{"lat": 41.41, "lon": -87.79}, {"lat": 41.59, "lon": -87.61}]}
    state["answer"] = lambda b: OOM if b[2] - b[0] > 0.15 else {"elements": [road]}
    src = surface.cached_fast_roads(41.45, -87.75, 41.55, -87.65)
    assert len(asked) == 5                                           # the tile, then quarters
    assert src.way_count == 1 and src.kind((41.5, -87.7), "US 30").fast


def test_a_retry_only_asks_for_the_tiles_that_failed(server):
    asked, state = server
    bad = (41.4, -87.8)
    state["answer"] = lambda b: (requests.Timeout("slow") if b[:2] == bad
                                 else {"elements": []})
    with pytest.raises(RuntimeError, match="1 of 6 map tiles not read; Timeout"):
        surface.cached_fast_roads(41.25, -87.95, 41.55, -87.45, deadline_s=5)
    # a route that stays out of the missing tile can be checked already
    assert surface.fast_roads_for([[(41.3, -87.9), (41.3, -87.5)]], deadline_s=0)
    asked.clear()
    state["answer"] = lambda b: {"elements": []}
    line = [(41.3, -87.9), (41.45, -87.7)]
    assert surface.cached_fast_roads(41.25, -87.95, 41.55, -87.45).covers(line)
    assert [b[:2] for b in asked] == [bad]


def test_an_outage_stops_after_a_few_tiles(server):
    asked, state = server
    state["answer"] = lambda b: requests.Timeout("slow")
    with pytest.raises(RuntimeError, match="map tiles not read"):
        surface.cached_fast_roads(41.0, -88.0, 41.9, -87.1, deadline_s=5)
    assert len({b[:2] for b in asked}) <= 4                          # of 25


def test_quarters_that_were_read_are_kept_for_the_next_try(server):
    # live, 2026-12-22: a dense tile's quarters never all made it in one try
    asked, state = server
    slow = (41.5, -87.7)

    def answer(b, down=True):
        if b[2] - b[0] > 0.15:
            return OOM
        return requests.Timeout("slow") if down and b[:2] == slow else {"elements": []}
    state["answer"] = answer
    with pytest.raises(RuntimeError, match="1 of 1 map tiles not read"):
        surface.cached_fast_roads(41.45, -87.75, 41.55, -87.65, deadline_s=5)
    asked.clear()
    state["answer"] = lambda b: answer(b, down=False)
    assert surface.cached_fast_roads(41.45, -87.75, 41.55, -87.65)
    assert [b[:2] for b in asked] == [slow]                # not the tile, not the other three
    assert not surface._fast_parts


# ---- every server failing: a plan doesn't wait on them ----
def _never():
    return planner.concurrent.futures.Future()


def _timed(job, wait_s):
    t = time.monotonic()
    with pytest.raises(planner.concurrent.futures.TimeoutError):
        planner._lookup(job, wait_s)
    return time.monotonic() - t


def test_one_failed_round_means_down_and_one_answer_ends_it():
    restore = _stub(dict.fromkeys((A, B, C, D), _fail))
    try:
        assert not surface.servers_down()
        with pytest.raises(requests.Timeout):
            surface.overpass_json("q", 5)
        assert surface.servers_down()
        surface._mark_mirror(C, ok=True)
        assert not surface.servers_down()                    # three sick ones isn't an outage
        surface._mark_mirror(C, ok=False)
        surface._mirror_failed[A] -= surface.OUTAGE_S         # an old failure doesn't count
        assert not surface.servers_down()
    finally:
        restore()


def test_plans_stop_waiting_when_the_servers_are_down(monkeypatch):
    monkeypatch.setattr(planner, "DOWN_WAIT_S", 0.1)
    down = [False]
    monkeypatch.setattr(surface, "servers_down", lambda: down[0])
    assert _timed(_never(), 0.6) >= 0.6                       # up: the usual wait
    threading.Timer(0.3, lambda: down.__setitem__(0, True)).start()
    assert _timed(_never(), 5) < 1.5                          # goes down mid-wait
    assert _timed(_never(), 5) < 0.6
    ready = _never()
    ready.set_result("cached")
    assert planner._lookup(ready, 5) == "cached"              # what we have is still used


def test_lookup_passes_on_the_lookups_own_error():
    job = _never()
    job.set_exception(RuntimeError("no mirror"))
    with pytest.raises(RuntimeError, match="no mirror"):
        planner._lookup(job, 5)

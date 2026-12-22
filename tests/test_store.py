"""Offline tests for the store (store.py) and what survives a deploy with it."""
import json
import logging

import pytest
import requests

import mcp_server
import webapp
from tests import fake_store
from tests.test_mcp import INIT, _call, _no_prefetch, _result, _run  # noqa: F401
from tests.test_workout import TEMPO_2X12, _stub_planner
from windroute import existing, routing, store

PLAN = {"start": "CBC", "start_time": "2026-12-19T09:00", "distance": 24,
        "workout": TEMPO_2X12}


@pytest.fixture
def fake(monkeypatch):
    return fake_store.install(monkeypatch)


def _deploy(monkeypatch, tmp_path):
    """What a deploy wipes: plans in memory and the files on disk."""
    monkeypatch.setattr(mcp_server, "_plans", {})
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path / "after")


# -- the store itself -------------------------------------------------------------- #
def test_values_come_back_and_expire_on_their_own(fake):
    assert store.put("a:1", {"x": [1, "é"]}, 60) and store.put("b", 2)
    assert store.get_many(["a:1", "b", "none"]) == {"a:1": {"x": [1, "é"]}, "b": 2}
    assert fake.ttl == {"brg1:a:1": 60, "brg1:b": None}
    assert [c[0] for c in fake.commands].count("MGET") == 1


def test_off_without_settings_and_never_over_plain_http(monkeypatch):
    monkeypatch.setattr(store.requests, "post", lambda *a, **k: pytest.fail("is off"))
    assert not store.put("a", 1) and store.get("a") is None and store.newest("l", 3) == []
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "t")
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "http://example.com")
    assert not store.enabled() and store.get("a") is None


@pytest.mark.parametrize("fail", [requests.ConnectionError("https://fake t0ken"), 401, 429])
def test_an_outage_is_quiet_short_and_keeps_the_token_out_of_the_log(fake, caplog, fail):
    fake.fail = fail
    with caplog.at_level(logging.WARNING):
        assert store.get("a") is None and not store.put("a", 1)
    assert len(caplog.records) == 1                      # the second call didn't try
    assert "t0ken" not in caplog.text and "fake" not in caplog.text


def test_a_refused_command_counts_as_down(fake, monkeypatch):
    monkeypatch.setattr(store.requests, "post", lambda *a, **k: fake_store._Resp(
        200, [{"error": "ERR max requests limit exceeded"}]))
    assert store.get("a") is None and store._down_until > 0


def test_damaged_values_read_as_missing(fake):
    fake.data["brg1:a"] = "not base64!"
    fake.data["brg1:b"] = store._pack({"ok": 1})[:-8]
    assert store.get_many(["a", "b"]) == {}


def test_lists_keep_the_newest_once(fake):
    for r in ("r1", "r2", "r3", "r1"):
        store.push("routes", r, keep=2)
    assert store.newest("routes", 5) == ["r1", "r3"]


def test_an_idle_day_gets_one_small_write(fake, monkeypatch):
    class Now:
        def __init__(self, target, args, daemon):
            self.go = lambda: target(*args)

        def start(self):
            self.go()
    monkeypatch.setattr(store.threading, "Thread", Now)
    client = webapp.app.test_client()
    client.get("/healthz")
    client.get("/healthz")
    assert [c[:2] for c in fake.commands] == [("SET", "brg1:alive")]


# -- routes as data ------------------------------------------------------------------ #
def test_a_route_survives_as_json():
    from tests.test_workout import _out_back
    c = _out_back(12.0)
    c.road_names = [routing.RoadName("Race St", 3, 8, True)] * (len(c.coords) - 1) + [""]
    c.eles, c.busy_frac, c.names_known = [200.04] * len(c.coords), 0.12, False
    d = existing.from_dict(json.loads(json.dumps(existing.to_dict(c))))
    assert d.coords == [(round(a, 6), round(b, 6)) for a, b in c.coords]
    assert d.road_names == c.road_names and d.road_names[0].waytype == 3
    assert d.road_names[0].paved is True and d.road_names[-1].paved is None
    assert (d.busy_frac, d.names_known, d.distance_km) == (0.12, False, c.distance_km)


# -- across a deploy ----------------------------------------------------------------- #
def test_plan_files_and_link_survive_a_deploy(fake, monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path / "before")
    _, r = _run([INIT, _call("plan_route", PLAN)])
    before = _result(r)
    pid = before["plan_id"]
    _, f = _run([INIT, _call("get_route_file", {"plan_id": pid, "inline": True})])
    _deploy(monkeypatch, tmp_path)

    _, p, g, x, u = _run([INIT, _call("get_plan", {"plan_id": pid}),
                          _call("get_route_file", {"plan_id": pid, "inline": True}, 3),
                          _call("get_route_file", {"plan_id": pid, "option": 9}, 4),
                          _call("get_plan", {"plan_id": "00000000"}, 5)])
    assert _result(p) == before
    assert _result(g)["content"] == _result(f)["content"] and "Tempo1 go" in _result(g)["content"]
    assert "option must be" in _result(x)["error"] and "Unknown" in _result(u)["error"]
    sid = before["share_url"].rsplit("/", 1)[1]
    r = webapp.app.test_client().get(f"/s/{sid}")
    assert r.status_code == 302 and r.headers["Location"].startswith("/share#")
    week = 7 * 24 * 3600
    assert {k: v for k, v in fake.ttl.items() if v != week} == {}


def test_sending_and_refitting_after_a_deploy(fake, monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(webapp, "_rwgps_config", lambda: ("k", "t", ""))
    sent = []
    monkeypatch.setattr(webapp, "send_to_rwgps", lambda data, *a, **k: sent.append(data) or {
        "url": "https://ridewithgps.com/routes/42"})
    _, r = _run([INIT, _call("plan_route", PLAN)])
    pid = _result(r)["plan_id"]
    _deploy(monkeypatch, tmp_path)
    _, s = _run([INIT, _call("send_to_rwgps", {"plan_id": pid})])
    out = _result(s)
    assert out["url"].endswith("/42") and b"Tempo1 go" in sent[0]
    assert "Route: ridewithgps.com/routes/42 from" in out["intervals_workout"]
    _deploy(monkeypatch, tmp_path)
    _, again, plan, fit = _run([
        INIT, _call("send_to_rwgps", {"plan_id": pid}),
        _call("get_plan", {"plan_id": pid}, 3),
        _call("fit_workout_to_route", {"plan_id": pid, "start_time": "2026-12-20T09:00",
                                       "workout": TEMPO_2X12}, 4)])
    assert _result(again)["url"].endswith("/42") and len(sent) == 1      # not sent twice
    assert "routes/42" in _result(plan)["options"][0]["intervals_workout"]
    assert _result(fit)["status"] == "done" and _result(fit)["options"][0]["efforts"]
    assert mcp_server.LINK_SLOT not in json.dumps([_result(x) for x in (s, again, plan, fit)])


def test_a_plan_nobody_polled_is_kept_too(fake, monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(mcp_server, "PLAN_WAIT_S", 0.0)
    _, r = _run([INIT, _call("plan_route", PLAN)])
    pid = _result(r)["plan_id"]
    job = mcp_server._plans[pid]
    job["future"].result(timeout=20)
    mcp_server._executor.submit(int).result(timeout=20)
    mcp_server._executor.submit(int).result(timeout=20)
    with job["lock"]:
        assert f"brg1:plan:{pid}" in fake.data


def test_links_are_still_local_when_the_store_is_down(fake, monkeypatch, tmp_path):
    fake.fail = 500
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    sid = webapp.store_short_link("abc")
    assert webapp.app.test_client().get(f"/s/{sid}").status_code == 302


def test_guessing_link_ids_cant_drain_the_store(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(webapp, "_rl_hits", type(webapp._rl_hits)(list))
    client = webapp.app.test_client()
    for k in range(webapp.RL_MAX + 20):
        assert client.get(f"/s/{k:08d}").status_code == 404
    client.get("/s/..%2f..%2fx")
    assert sum(c[0] == "MGET" for c in fake.commands) == webapp.RL_MAX

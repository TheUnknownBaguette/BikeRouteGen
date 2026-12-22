"""Smoke tests for the MCP endpoint (mcp_server.py, mounted by asgi.py).

Runs the real ASGI app (Starlette + the MCP SDK + Flask through a2wsgi) in-process
with an offline planner (stubbed geocode / wind / candidates, as in test_workout),
speaking plain JSON-RPC over HTTP, so the secret path, Host checks, tool schemas and
tool outputs are all exercised. No network.
"""
import asyncio
import base64
import json
import os
import re
import zlib

import httpx2
import pytest

import asgi
import mcp_server
import webapp
from tests.test_workout import TEMPO_2X12, _stub_planner

SECRET = "s3cr3t" * 6                       # 36 characters
HOST = "bikeroutegen.onrender.com"
ACCEPT = {"Accept": "application/json, text/event-stream",
          "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}


@pytest.fixture(autouse=True)
def _no_prefetch(monkeypatch):
    """Keep the connector tests offline. Left real, two things hit the network:
    - get_wind warms the road / wind / land-cover lookups in background threads that
      outlive the test; on CI (cold caches) a straggling Overpass read then called
      test_overpass_reliability's stubbed mirrors and failed it at random. Recorded
      here instead.
    - plan_route plans with the OSM traffic / service-road / land-cover reads on and
      waits up to LOOKUP_WAIT_S for them, so a slow Overpass pushed the plan past
      PLAN_WAIT_S and the test got 'running' instead of 'done'. Switched off here, as
      in test_workout's own planner tests."""
    calls = []
    monkeypatch.setattr(mcp_server.planner, "prefetch_area",
                        lambda *a, **k: calls.append((a, k)))
    real = mcp_server.planner.plan_routes

    def offline(*a, **k):
        return real(*a, **{**k, "fast_roads": False, "service_roads": False,
                           "wind_exposure": False, "corrections": False})
    monkeypatch.setattr(mcp_server.planner, "plan_routes", offline)
    return calls


def _run(calls, host=HOST, path=None, secret=SECRET):
    """POST each JSON-RPC body in `calls` to the MCP path of a fresh app; return the
    responses (the SDK's session manager runs once per app)."""
    app = asgi.create_app(secret)

    async def go():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url=f"https://{host}") as cl:
                out = []
                for body in calls:
                    r = await cl.post(path or f"/mcp/{SECRET}", json=body,
                                      headers={**ACCEPT, "Host": host})
                    out.append(r)
                return out
    return asyncio.run(go())


def _get(app, path):
    async def go():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=f"https://{HOST}") as cl:
            return await cl.get(path, headers={"Host": HOST})
    return asyncio.run(go())


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}}}


def _call(name, args, rid=2):
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": name, "arguments": args}}


def _result(resp):
    body = resp.json()
    assert "error" not in body, body
    res = body["result"]
    assert not res.get("isError"), res
    return res.get("structuredContent") or json.loads(res["content"][0]["text"])


# --------------------------------------------------------------------------- #
def test_secret_rules():
    assert mcp_server.secret_ok(SECRET)
    assert not mcp_server.secret_ok("")
    assert not mcp_server.secret_ok("short")
    assert not mcp_server.secret_ok("x" * 31)
    assert not mcp_server.secret_ok("a/b" * 20)


def test_no_secret_means_no_mcp_and_the_site_still_works():
    app = asgi.create_app("")
    assert _get(app, "/healthz").text == "ok"
    assert _get(app, f"/mcp/{SECRET}").status_code == 404


def test_wrong_secret_is_rejected():
    (r,) = _run([INIT], path="/mcp/" + "x" * 36)
    assert r.status_code == 404
    (r,) = _run([INIT], path="/mcp")
    assert r.status_code == 404


def test_initialize_on_the_render_host_and_reject_other_hosts():
    (ok,) = _run([INIT])
    assert ok.status_code == 200, ok.text
    assert ok.json()["result"]["serverInfo"]["name"] == "BikeRouteGen"
    (bad,) = _run([INIT], host="evil.example.com")
    assert bad.status_code == 421


def test_tools_are_listed_with_schemas():
    _, r = _run([INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert set(tools) >= {"plan_route", "get_plan", "get_route_file", "send_to_rwgps",
                          "get_wind", "list_saved_starts", "fit_workout_to_route",
                          "get_conditions", "list_past_routes"}
    props = tools["plan_route"]["inputSchema"]["properties"]
    assert {"start", "distance", "start_time", "pace_mph", "workout"} <= set(props)
    assert {"start", "start_time"} == set(tools["plan_route"]["inputSchema"]["required"])
    # the server runs in UTC: a missing start time must not silently mean server-"now"
    assert "start_time" in tools["plan_route"]["inputSchema"]["required"]
    assert "start_time" in tools["get_wind"]["inputSchema"]["required"]


def test_plan_route_with_a_workout_then_files_and_starts(monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(mcp_server, "PUBLIC_URL", "https://bikeroutegen.onrender.com")
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    args = {"start": "CBC", "distance": 36, "unit": "mi",
            "start_time": "2026-12-19T09:00:00-06:00", "pace_mph": 17,
            "workout": TEMPO_2X12}
    _, r = _run([INIT, _call("plan_route", args)])
    plan = _result(r)
    assert plan["status"] == "done", plan
    assert plan["start"] == "CBC (Campus Bike Center)"
    assert re.match(r"^https://bikeroutegen\.onrender\.com/s/[A-Za-z0-9_-]{8}$", plan["share_url"])
    top = plan["options"][0]
    assert top["workout_fits"] and len(top["efforts"]) == 2
    eff = top["efforts"][0]
    assert eff["label"] == "Tempo 1" and eff["direction"] == "north"
    assert {"start_km", "end_km", "start_mi", "end_mi", "start_time", "end_time",
            "road", "headwind_mph", "grade_pct"} <= set(eff)
    text = top["intervals_workout"]
    assert "- Tempo-1 Race St " in text and text.rstrip().endswith("- Cooldown 3km 50%")
    assert top["wind"]["headwind_pct"] > 0 and top["wind"]["tailwind_pct"] > 0
    assert len(json.dumps(plan)) < 20000          # small (the share link is most of it)

    pid = plan["plan_id"]
    _, f, g, s = _run([INIT, _call("get_route_file", {"plan_id": pid, "format": "tcx"}),
                            _call("get_plan", {"plan_id": pid}, 3),
                            _call("list_saved_starts", {}, 4)])
    file = _result(f)
    assert file["url"].endswith(f"/download/{pid}-0.tcx")
    xml = (webapp.OUT_DIR / f"{pid}-0.tcx").read_text(encoding="utf-8")
    assert "<Name>Tempo1 go</Name>" in xml and "Tempo 1 start" in xml
    assert _result(g)["plan_id"] == pid
    names = [x["name"] for x in _result(s)["starts"]]
    assert "CBC (Campus Bike Center)" in names


def test_plan_route_rejects_a_bad_workout_without_planning(monkeypatch):
    _stub_planner(monkeypatch)
    bad = {"efforts": [{"label": "x", "duration_min": 10, "target_pct_ftp": [300, 320]}]}
    _, r = _run([INIT, _call("plan_route", {"start": "40.1,-88.2", "distance": 20,
                                            "start_time": "2026-12-19T09:00",
                                            "workout": bad})])
    out = _result(r)
    assert out["status"] == "error" and "target_pct_ftp" in out["error"]


def test_get_wind_uses_the_hourly_forecast(monkeypatch, _no_prefetch):
    rows = [{"time": "2026-12-19T09:00", "speed_mph": 11.0, "gust_mph": 19.0, "from_deg": 0}]
    monkeypatch.setattr(mcp_server.windmod, "hourly_forecast", lambda *a, **k: [dict(r) for r in rows])
    _, r = _run([INIT, _call("get_wind", {"start": "CBC",
                                               "start_time": "2026-12-19T09:00"})])
    out = _result(r)
    assert out["hourly"][0]["from"] == "N" and out["hourly"][0]["gust_mph"] == 19.0
    assert _no_prefetch == [((40.104, -88.2402, 60.0), {"exact": True})]   # warmed, offline


def test_saved_starts_from_env_are_added(monkeypatch):
    monkeypatch.setenv("MCP_SAVED_STARTS", "Home=41.5,-87.8")
    assert mcp_server.find_start("home")["lat"] == 41.5
    monkeypatch.setenv("MCP_SAVED_STARTS", '[{"name": "Work", "lat": 1, "lng": 2}]')
    assert mcp_server.find_start("work")["lng"] == 2.0


def test_share_fragment_decodes_like_share_js():
    payload = {"unit": "mi", "ride_type": "road", "plan": {"label": "x"}, "field": None,
               "routes": [{"id": 0, "pick": True, "card": {"headline": "Top pick"},
                           "color": "#2563eb", "title": "t", "meta": "m",
                           "coords": [[40.1, -88.2], [40.2, -88.2], [40.3, -88.2]],
                           "eles": [200, 201, 202]},
                          {"id": 1, "pick": False, "card": {}, "color": "#7c3aed",
                           "title": "", "meta": "", "coords": [[0, 0], [1, 1]], "eles": []}]}
    code = webapp.share_fragment(payload, selected=0)
    assert code.startswith("z")
    raw = base64.urlsafe_b64decode(code[1:] + "=" * (-len(code[1:]) % 4))
    d = json.loads(zlib.decompress(raw, -15))
    assert d["v"] == 1 and d["s"] == 0 and len(d["r"]) == 1        # picks only
    r = d["r"][0]
    assert r["la"] == [4010000, 20000] and r["ln"] == [-8820000, 0]     # collinear middle dropped
    assert r["el"] == [200, 2]


def test_healthz():
    assert webapp.app.test_client().get("/healthz").data == b"ok"


def test_short_link_redirects_to_the_share_page(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    sid = webapp.store_short_link("zABC-def_123")
    client = webapp.app.test_client()
    r = client.get(f"/s/{sid}")
    assert r.status_code == 302 and r.headers["Location"] == "/share#zABC-def_123"
    assert client.get("/s/nope1234").status_code == 404
    assert client.get("/s/../etc").status_code == 404
    old = tmp_path / f"{sid}.txt"
    os.utime(old, (0, 0))                                   # expired
    assert client.get(f"/s/{sid}").status_code == 404


def test_a_workout_that_fits_nowhere_comes_back_with_resendable_changes(monkeypatch, tmp_path):
    _stub_planner(monkeypatch)
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    long3 = {**TEMPO_2X12, "efforts": [dict(TEMPO_2X12["efforts"][0], label=f"T {k}",
                                            duration_min=25) for k in (1, 2, 3)]}
    args = {"start": "CBC", "distance": 36, "start_time": "2026-12-19T09:00"}
    _, r = _run([INIT, _call("plan_route", {**args, "workout": long3})])
    plan = _result(r)
    assert not any(o["workout_fits"] for o in plan["options"])
    pick = plan["closest_fits"][0]
    assert pick["change"] and pick["fits_route"]["name"] and pick["efforts"]
    _, r = _run([INIT, _call("plan_route", {**args, "workout": pick["workout"]})])
    again = _result(r)
    assert again["options"][0]["workout_fits"] and "closest_fits" not in again

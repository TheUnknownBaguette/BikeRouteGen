"""The club /route slash command (discord_bot.py, mounted by asgi.py).

Runs the real ASGI app with a throwaway Ed25519 key standing in for Discord's, an
offline planner (test_workout's stubs + test_club's club), the worker run inline, and
the webhook edit captured instead of sent. No network.
"""
import asyncio
import datetime as dt
import json
import re

import httpx2
import pytest
from nacl.signing import SigningKey

import asgi
import discord_bot
import webapp
from tests.test_club import _test_club
from tests.test_workout import _stub_planner

KEY = SigningKey.generate()
PUB = KEY.verify_key.encode().hex()


class _Inline:
    def submit(self, fn, *a, **k):
        fn(*a, **k)


@pytest.fixture
def bot(monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", PUB)
    monkeypatch.setenv("CLUB_PUBLIC_URL", "https://routes.example.org")
    monkeypatch.setattr(webapp, "CLUB", _test_club())
    monkeypatch.setattr(webapp, "SHORT_DIR", tmp_path)
    monkeypatch.setattr(webapp, "_rate_limited", lambda ip: False)
    monkeypatch.setattr(discord_bot, "_executor", _Inline())
    monkeypatch.setattr(discord_bot, "_user_hits", {})
    monkeypatch.setattr(discord_bot, "_plans", {})
    monkeypatch.setattr(discord_bot, "rwgps_ok", lambda: True)
    _stub_planner(monkeypatch)
    real = discord_bot.planner.plan_routes
    monkeypatch.setattr(discord_bot.planner, "plan_routes", lambda *a, **k: real(
        *a, **{**k, "fast_roads": False, "service_roads": False,
               "wind_exposure": False, "corrections": False}))
    edits = []
    monkeypatch.setattr(discord_bot, "edit_original",
                        lambda app_id, token, msg: edits.append((app_id, token, msg)))
    return edits


def _post(body, sign=True, key=KEY):
    raw = json.dumps(body).encode()
    ts = "1766000000"
    sig = key.sign(ts.encode() + raw).signature.hex() if sign else "00" * 64
    app = asgi.create_app("")

    async def go():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="https://x") as cl:
            return await cl.post("/discord/interactions", content=raw, headers={
                "X-Signature-Ed25519": sig, "X-Signature-Timestamp": ts,
                "Content-Type": "application/json"})
    return asyncio.run(go())


def _command(**opts):
    return {"type": 2, "application_id": "123", "token": "tok",
            "member": {"user": {"id": "42"}},
            "data": {"name": "route", "options": [{"name": k, "value": v}
                                                  for k, v in opts.items()]}}


def test_ping_and_signature(bot):
    assert _post({"type": 1}).json() == {"type": 1}
    assert _post({"type": 1}, sign=False).status_code == 401
    assert _post({"type": 1}, key=SigningKey.generate()).status_code == 401


def test_no_route_without_key_or_club(monkeypatch):
    monkeypatch.delenv("DISCORD_PUBLIC_KEY", raising=False)
    assert not discord_bot.enabled()
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", PUB)
    monkeypatch.setattr(webapp, "CLUB", None)
    assert not discord_bot.enabled()
    assert _post({"type": 1}).status_code in (404, 405)


def test_route_command_defers_then_posts_the_club_plan(bot):
    r = _post(_command(distance=20, start="b", when="tomorrow 9am"))
    assert r.json() == {"type": 5}
    (app_id, token, msg), = bot
    assert (app_id, token) == ("123", "tok")
    emb = msg["embeds"][0]
    assert emb["title"].startswith("20 mi road from Other")
    assert "Wind at the start" in emb["description"]
    assert 1 <= len(emb["fields"]) <= 3 and emb["fields"][0]["name"].startswith("1. ")
    assert emb["fields"][0]["name"].endswith(" · Recommended")
    maps = msg["components"][0]["components"]
    assert all(re.match(r"^https://routes\.example\.org/s/[A-Za-z0-9_-]{8}$", b["url"])
               for b in maps)
    sends = msg["components"][1]["components"]
    assert sends[0]["custom_id"].startswith("rwgps:")
    assert msg["allowed_mentions"] == {"parse": []} and "<@42>" in msg["content"]
    plan = next(iter(discord_bot._plans.values()))
    assert plan["inputs"]["club_start"] == "b"


def test_bad_input_answers_only_the_asker(bot):
    r = _post(_command(distance=500)).json()
    assert r["type"] == 4 and r["data"]["flags"] == discord_bot.EPHEMERAL
    assert "Distance must be" in r["data"]["content"]
    assert not bot


def test_per_user_limit(bot, monkeypatch):
    monkeypatch.setattr(discord_bot, "USER_PLANS", 1)
    assert _post(_command(distance=20)).json()["type"] == 5
    r = _post(_command(distance=20)).json()
    assert r["type"] == 4 and "a lot of routes" in r["data"]["content"]


def test_rwgps_button(bot, monkeypatch):
    _post(_command(distance=20))
    pid = next(iter(discord_bot._plans))
    sent = []
    monkeypatch.setattr(webapp, "send_to_rwgps", lambda data, name, desc, fn: sent.append(
        (data, name)) or {"url": "https://ridewithgps.com/routes/1"})
    click = {"type": 3, "application_id": "123", "token": "t2",
             "member": {"user": {"id": "42"}}, "data": {"custom_id": f"rwgps:{pid}:0"}}
    assert _post(click).json() == {"type": 5}
    assert sent and sent[0][0].startswith(b"<?xml")
    assert "ridewithgps.com/routes/1" in bot[-1][2]["content"]
    again = _post(click).json()                       # no second upload
    assert again["type"] == 4 and "Already on Ride with GPS" in again["data"]["content"]
    assert len(sent) == 1
    gone = _post({**click, "data": {"custom_id": "rwgps:deadbeef:0"}}).json()
    assert "expired" in gone["data"]["content"]


NOW = dt.datetime(2026, 12, 18, 21, 15)               # a Friday evening


@pytest.mark.parametrize("text, want", [
    ("", dt.datetime(2026, 12, 19, 8, 0)),             # next hour is night -> morning
    ("Sat 8am", dt.datetime(2026, 12, 19, 8, 0)),
    ("tomorrow 7:30", dt.datetime(2026, 12, 19, 7, 30)),
    ("7am", dt.datetime(2026, 12, 19, 7, 0)),         # passed today -> tomorrow
    ("2026-12-20 9:00", dt.datetime(2026, 12, 20, 9, 0)),
    ("tomorrow", dt.datetime(2026, 12, 19, 8, 0)),
])
def test_parse_when(text, want):
    assert discord_bot.parse_when(text, NOW) == want


@pytest.mark.parametrize("text", ["2026-12-01 9:00", "2027-02-01 9:00", "today 7am", "blarg",
                                  "2026-12-18 7:00", "Fri 7am"])
def test_parse_when_rejects(text):
    with pytest.raises(ValueError):          # a named day or date is never moved
        discord_bot.parse_when(text, NOW)


def test_default_start_is_the_next_daytime_hour():
    at = lambda h, m=10: discord_bot.parse_when("", dt.datetime(2026, 12, 18, h, m))
    assert at(13) == dt.datetime(2026, 12, 18, 14, 0)
    assert at(18) == dt.datetime(2026, 12, 18, 19, 0)
    assert at(23) == dt.datetime(2026, 12, 19, 8, 0)    # was: midnight
    assert at(2) == dt.datetime(2026, 12, 18, 8, 0)     # small hours: this morning
    assert at(5) == dt.datetime(2026, 12, 18, 6, 0)


def test_parse_when_weekday_on_that_day():
    sat_evening = dt.datetime(2026, 12, 19, 20, 0)
    with pytest.raises(ValueError):          # not silently Sunday
        discord_bot.parse_when("Sat 8am", sat_evening)
    assert discord_bot.parse_when("Sun 8am", sat_evening) == dt.datetime(2026, 12, 20, 8, 0)
    assert discord_bot.parse_when("8am", sat_evening) == dt.datetime(2026, 12, 20, 8, 0)


def test_command_spec_lists_the_club_starts():
    spec = discord_bot.command_spec(_test_club())
    assert spec["name"] == "route" and spec["options"][0]["required"]
    starts = spec["options"][1]["choices"]
    assert [c["value"] for c in starts] == ["a", "b"]
    assert len(json.dumps(spec)) < 4000

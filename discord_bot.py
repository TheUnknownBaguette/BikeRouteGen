"""Discord front-end for club mode: the `/route` slash command.

    /route distance:50 start:CBC when:Sat 8am

A thin layer like `webapp.py` and `mcp_server.py`: it plans with the club site's
settings (`webapp.CLUB`, the club's ORS key, the club's starts and exits), describes
the plan with the same `webapp.build_results` cards, and links the club-themed share
page. No routing or scoring logic lives here.

How it reaches Discord: no bot process and no gateway connection. Discord POSTs each
interaction to `/discord/interactions` on the service that already runs the site
(`asgi.py` mounts it), signed with the application's Ed25519 key. Discord wants an
answer within 3 s, so the command answers "thinking..." at once (a deferred reply),
plans in a worker thread, then edits that reply through the interaction's webhook
(allowed for 15 minutes, with no bot token).

Host settings (Render env):
    DISCORD_PUBLIC_KEY   the application's public key (Developer Portal > General)
    DISCORD_APP_ID       the application id (same page)
    CLUB_PUBLIC_URL      optional; the club site's address for links (default: the
                         first CLUB_HOSTS name, else PUBLIC_URL)
    CLUB_TZ              optional; the club's time zone (default America/Chicago)
Without DISCORD_PUBLIC_KEY or a club (CLUB_CONFIG) the route doesn't exist.
`scripts/register_discord_commands.py` registers the command (run once, locally).
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
import re
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import requests
from dateutil import parser as dateparser
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import webapp
from windroute import cues, engine, planner
from windroute import workout as workoutmod

API = "https://discord.com/api/v10"
COMMAND = "route"
EPHEMERAL = 64                        # message flag: only the user who asked sees it
ORANGE = 0xFF5F05                     # Illinois Orange (brand.illinois.edu)
PLAN_TTL_S = 6 * 3600
PLAN_MAX = 40
LOOKUP_WAIT_S = 12.0                  # as the connector: no form prefetch here
MAX_DAYS_AHEAD = 14                   # the wind forecast doesn't reach further
USER_PLANS = int(os.environ.get("DISCORD_PLANS_PER_USER", "4"))   # per user ...
USER_WINDOW_S = 600                                               # ... per 10 min
DIST_LIMITS = {"mi": (5, 150), "km": (8, 240)}
PACE_LIMITS = {"mi": (8, 30), "km": (13, 48)}
PACE_DEFAULT = {"mi": 17.0, "km": 27.0}
DAY_HOURS = (6, 19)                   # the default start (next hour) only in daytime
WEEKDAY = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)", re.I)

_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="discord")
_lock = threading.Lock()
_plans: dict[str, dict] = {}          # plan id -> {"result", "view", "links", "inputs", ...}
_user_hits: dict[str, list[float]] = {}


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def public_key() -> str:
    return os.environ.get("DISCORD_PUBLIC_KEY", "").strip()


def enabled() -> bool:
    """The endpoint exists only with a club and a well-formed public key."""
    return webapp.CLUB is not None and bool(re.fullmatch(r"[0-9a-fA-F]{64}", public_key()))


def club_url() -> str:
    url = os.environ.get("CLUB_PUBLIC_URL", "").strip()
    if not url and webapp.CLUB_HOSTS:
        url = "https://" + sorted(webapp.CLUB_HOSTS)[0]
    return (url or os.environ.get("PUBLIC_URL", "https://bikeroutegen.onrender.com")).rstrip("/")


def club_tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("CLUB_TZ", "America/Chicago"))


def rwgps_ok() -> bool:
    """Show the Ride with GPS buttons? Only when sending is set up and has no
    passphrase (a passphrase means the owner wants uploads gated; Discord can't ask)."""
    cfg = webapp._rwgps_config()
    return cfg is not None and not cfg[2]


def command_spec(club) -> dict:
    """The /route command as Discord's API wants it (the register script sends it)."""
    starts = [{"name": (s.get("short") or s["name"])[:100], "value": s["id"]}
              for s in club.starts][:25]
    return {
        "name": COMMAND, "type": 1,
        "description": f"Plan a wind-smart {club.name} ride from a club start"[:100],
        "options": [
            {"type": 10, "name": "distance", "required": True,
             "description": "Ride distance (miles unless unit says km)",
             "min_value": DIST_LIMITS["mi"][0], "max_value": DIST_LIMITS["km"][1]},
            {"type": 3, "name": "start", "description": "Club start (default: the first one)",
             "choices": starts},
            {"type": 3, "name": "when", "max_length": 60,
             "description": "Start time, e.g. 'Sat 8am' or 'tomorrow 7:30' (local). "
                            "Default: next hour"},
            {"type": 3, "name": "type", "description": "Surface (default road)",
             "choices": [{"name": "road", "value": "road"},
                         {"name": "gravel", "value": "gravel"}]},
            {"type": 10, "name": "pace", "description": "Still-air average speed "
             "(mph, or km/h with unit km; default 17 mph)", "min_value": 8, "max_value": 48},
            {"type": 3, "name": "unit", "description": "Distance unit (default mi)",
             "choices": [{"name": "mi", "value": "mi"}, {"name": "km", "value": "km"}]},
        ],
    }


# --------------------------------------------------------------------------- #
# Input checks
# --------------------------------------------------------------------------- #
def verify(body: bytes, signature: str, timestamp: str, key: str | None = None) -> bool:
    try:
        VerifyKey(bytes.fromhex(key or public_key())).verify(
            timestamp.encode() + body, bytes.fromhex(signature))
        return True
    except (BadSignatureError, ValueError, TypeError):
        return False


def parse_when(text: str | None, now: dt.datetime) -> dt.datetime:
    """Free text -> naive local start time. Empty = the next full hour if that's in
    the daytime (DAY_HOURS), else 8 AM the next morning. A bare time that has already
    passed today means tomorrow ("7am" asked at 9pm)."""
    if not text or not text.strip():
        nxt = (now + dt.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        if DAY_HOURS[0] <= nxt.hour <= DAY_HOURS[1]:
            return nxt
        morning = nxt.replace(hour=8)
        return morning if morning > now else morning + dt.timedelta(days=1)
    t = text.strip().lower()
    base = now.replace(hour=8, minute=0, second=0, microsecond=0)
    day = None
    for word, add in (("tomorrow", 1), ("today", 0), ("tonight", 0)):
        if word in t:
            t, day = t.replace(word, " ").strip(), add
    try:
        when = (dateparser.parse(t, default=base) if t else base).replace(tzinfo=None)
        # Named a day? A weekday, or a date (which gives the same day from any default).
        dated = bool(t) and (bool(WEEKDAY.search(t)) or dateparser.parse(
            t, default=base + dt.timedelta(days=1)).date() == when.date())
    except (ValueError, OverflowError):
        raise ValueError(f"Couldn't read the time {text!r}. Try 'Sat 8am' or "
                         "'2026-12-20 9:00'.") from None
    if day:
        when += dt.timedelta(days=day)
    late = now - dt.timedelta(minutes=30)
    if when < late and when.date() == now.date() and day is None and not dated:
        when += dt.timedelta(days=1)             # a bare "7am" asked in the evening
    if when < late:
        raise ValueError("That start time has already passed.")
    if when > now + dt.timedelta(days=MAX_DAYS_AHEAD):
        raise ValueError(f"The wind forecast only reaches {MAX_DAYS_AHEAD} days ahead.")
    return when


def _user_limited(uid: str) -> bool:
    now = time.time()
    with _lock:
        recent = [t for t in _user_hits.get(uid, []) if t > now - USER_WINDOW_S]
        if len(recent) >= USER_PLANS:
            _user_hits[uid] = recent
            return True
        _user_hits[uid] = recent + [now]
        if len(_user_hits) > 2048:
            for k in [k for k, v in _user_hits.items() if not v or v[-1] < now - USER_WINDOW_S]:
                _user_hits.pop(k, None)
        return False


def _sweep():
    now = time.time()
    with _lock:
        for k in [k for k, j in _plans.items() if now - j["created"] > PLAN_TTL_S]:
            _plans.pop(k, None)
        while len(_plans) > PLAN_MAX:
            _plans.pop(min(_plans, key=lambda k: _plans[k]["created"]))


def read_options(opts: dict, club, now: dt.datetime) -> dict:
    """Command options -> planner inputs. Raises ValueError with a rider-readable message."""
    unit = opts.get("unit") if opts.get("unit") in DIST_LIMITS else "mi"
    try:
        distance = float(opts.get("distance"))
    except (TypeError, ValueError):
        raise ValueError("Give a distance, e.g. 40.") from None
    lo, hi = DIST_LIMITS[unit]
    if not lo <= distance <= hi:
        raise ValueError(f"Distance must be {lo}-{hi} {unit}.")
    pace = float(opts.get("pace") or PACE_DEFAULT[unit])
    plo, phi = PACE_LIMITS[unit]
    if not plo <= pace <= phi:
        raise ValueError(f"Pace must be {plo}-{phi} {'mph' if unit == 'mi' else 'km/h'}.")
    ids = [s["id"] for s in club.starts]
    start = opts.get("start") if opts.get("start") in ids else ids[0]
    ride_type = opts.get("type") if opts.get("type") in ("road", "gravel") else "road"
    return {"distance": distance, "unit": unit, "pace": pace, "club_start": start,
            "ride_type": ride_type, "when": parse_when(opts.get("when"), now)}


# --------------------------------------------------------------------------- #
# Discord HTTP (the interaction's webhook: no bot token needed)
# --------------------------------------------------------------------------- #
def _app_id(data: dict) -> str:
    return str(data.get("application_id") or os.environ.get("DISCORD_APP_ID", ""))


def edit_original(app_id: str, token: str, message: dict) -> None:
    url = f"{API}/webhooks/{app_id}/{token}/messages/@original"
    for _ in range(3):
        try:
            r = requests.patch(url, json=message, timeout=15)
        except requests.RequestException as exc:
            webapp.app.logger.warning("discord edit failed: %r", exc)
            time.sleep(2)
            continue
        if r.status_code == 429:                       # rate limited: wait as told
            try:
                wait = float(r.json().get("retry_after", 1))
            except ValueError:
                wait = 1.0
            time.sleep(min(wait, 10))
            continue
        if r.status_code >= 400:
            webapp.app.logger.warning("discord edit %s: %s", r.status_code, r.text[:300])
        return


def _reply(text: str, ephemeral: bool = True) -> JSONResponse:
    data = {"content": text, "allowed_mentions": {"parse": []}}
    if ephemeral:
        data["flags"] = EPHEMERAL
    return JSONResponse({"type": 4, "data": data})


# --------------------------------------------------------------------------- #
# Planning + the reply message
# --------------------------------------------------------------------------- #
def run_plan(plan_id: str, inputs: dict) -> dict:
    club = webapp.CLUB
    result = planner.plan_routes(
        location="club", distance=inputs["distance"], unit=inputs["unit"],
        start=inputs["when"].isoformat(timespec="minutes"), ride_type=inputs["ride_type"],
        shapes=list(webapp.FORM_DEFAULTS["shapes"]), tolerance=3.0, speed=inputs["pace"],
        candidates=10, api_key=webapp._ors_key(club), n_alternatives=2,
        club=club, club_start=inputs["club_start"], lookup_wait_s=LOOKUP_WAIT_S)
    planner.finish_lookups(result)
    webapp.app.logger.info("discord plan ok: %d ORS calls (process total %d); %s",
                           result.ors_calls, engine.ors_call_total(), result.timing_line())
    view = webapp.build_results(result, unit=inputs["unit"], ride_type=inputs["ride_type"],
                                pace=inputs["pace"], distance=inputs["distance"],
                                club=club, token=plan_id)
    base = club_url()
    links = [f"{base}/s/" + webapp.store_short_link(
                 webapp.share_fragment(view["payload"], selected=i))
             for i in range(len(result.options))]
    return {"result": result, "view": view, "links": links, "rwgps": {}}


def _climb(card) -> str:
    m = float(card["climb"].split()[0])
    return f"+{m * 3.281:,.0f} ft" if card["dist"].endswith("mi") else f"+{m:,.0f} m"


def plan_message(plan_id: str, job: dict, uid: str) -> dict:
    result, view, links, inputs = job["result"], job["view"], job["links"], job["inputs"]
    w = view["wind"]
    if w["known"]:
        gust = f", gusts {w['gust']:.0f}" if w["gust"] > w["mph"] + 3 else ""
        lines = [f"Wind at the start: from the **{w['from']}** at {w['mph']:.0f} mph{gust}."]
    else:
        lines = ["No wind forecast for that time; routes are ranked on roads only."]
    lines += [f"⚠️ {x}" for x in view["warnings"]]
    fields = []
    for i, card in enumerate(view["routes"][:len(links)]):
        tag = "Recommended" if i == 0 else card["headline"]
        body = [" · ".join(x for x in (card["dist"], _climb(card), card["ride_time"]) if x),
                card["wind_line"]]
        body += [f"• {r}" for r in card["reasons"][:2]]
        body.append(f"[Map]({links[i]})")
        fields.append({"name": f"{i + 1}. {card['name']} · {tag}"[:256],
                       "value": "\n".join(body)[:1024]})
    pace_unit = "mph" if inputs["unit"] == "mi" else "km/h"
    embed = {
        "title": (f"{inputs['distance']:g} {inputs['unit']} {inputs['ride_type']} from "
                  f"{result.location_label}")[:256],
        "description": (f"**{view['when_str']}** at {inputs['pace']:g} {pace_unit}\n"
                        + "\n".join(lines))[:4000],
        "color": ORANGE, "fields": fields,
        "footer": {"text": "Map links last 7 days; Ride with GPS keeps a lasting copy."
                   if rwgps_ok() else "Map links last 7 days."},
    }
    if links:
        embed["url"] = links[0]
    rows = []
    if links:
        rows.append({"type": 1, "components": [
            {"type": 2, "style": 5, "label": f"Map {i + 1}", "url": u}
            for i, u in enumerate(links)]})
    if rwgps_ok() and links:
        rows.append({"type": 1, "components": [
            {"type": 2, "style": 2, "label": f"Send {i + 1} to Ride with GPS",
             "custom_id": f"rwgps:{plan_id}:{i}"} for i in range(len(links))]})
    return {"content": f"<@{uid}>'s club route" if uid else "", "embeds": [embed],
            "components": rows, "allowed_mentions": {"parse": []}}


def plan_and_post(plan_id: str, inputs: dict, app_id: str, token: str, uid: str) -> None:
    """The worker: plan, keep the job, then edit the "thinking..." reply."""
    try:
        job = {**run_plan(plan_id, inputs), "inputs": inputs, "created": time.time()}
        with _lock:
            _plans[plan_id] = job
        _sweep()
        msg = plan_message(plan_id, job, uid)
    except (ValueError, RuntimeError) as exc:
        msg = {"content": f"Couldn't plan that ride: {str(exc)[:300]}",
               "allowed_mentions": {"parse": []}}
    except Exception:
        webapp.app.logger.exception("discord plan failed")
        msg = {"content": "Something went wrong building that plan; the routing or weather "
                          "service may be down. Try again in a few minutes.",
               "allowed_mentions": {"parse": []}}
    edit_original(app_id, token, msg)


def send_and_post(plan_id: str, option: int, app_id: str, token: str) -> None:
    """The worker for a Ride with GPS button: upload, then edit the deferred reply."""
    with _lock:
        job = _plans.get(plan_id)
    try:
        result, view, inputs = job["result"], job["view"], job["inputs"]
        c, card = view["order"][option], view["routes"][option]
        url = job["rwgps"].get(option)
        if not url:
            speed = inputs["pace"] if inputs["unit"] == "km" else inputs["pace"] * 1.609344
            data = cues.tcx_bytes(c.coords, c.eles, workoutmod.merged_cues(c, None, None),
                                  name=card["rw_name"], start=result.when, speed_kmh=speed)
            url = webapp.send_to_rwgps(data, card["rw_name"], card["rw_desc"],
                                       card["dlname"].rsplit(".", 1)[0] + ".tcx")["url"]
            job["rwgps"][option] = url
        text = f"**{card['name']}** on Ride with GPS: {url}"
    except webapp.RwgpsSendError as exc:
        text = f"Couldn't send it to Ride with GPS: {exc}"
    except Exception:
        webapp.app.logger.exception("discord rwgps send failed")
        text = "Couldn't send it to Ride with GPS; try again in a few minutes."
    edit_original(app_id, token, {"content": text, "allowed_mentions": {"parse": []}})


# --------------------------------------------------------------------------- #
# The endpoint
# --------------------------------------------------------------------------- #
def _user_id(data: dict) -> str:
    user = (data.get("member") or {}).get("user") or data.get("user") or {}
    return str(user.get("id", ""))


async def interactions(request: Request) -> Response:
    body = await request.body()
    if not verify(body, request.headers.get("X-Signature-Ed25519", ""),
                  request.headers.get("X-Signature-Timestamp", "")):
        return Response("invalid request signature", status_code=401)
    try:
        data = json.loads(body)
    except ValueError:
        return Response("bad json", status_code=400)
    kind = data.get("type")
    if kind == 1:                                              # PING
        return JSONResponse({"type": 1})
    if kind == 2 and (data.get("data") or {}).get("name") == COMMAND:
        return _route_command(data)
    if kind == 3 and str((data.get("data") or {}).get("custom_id", "")).startswith("rwgps:"):
        return _rwgps_button(data)
    return _reply("I don't know that command.")


def _route_command(data: dict) -> Response:
    club = webapp.CLUB
    uid = _user_id(data)
    opts = {o["name"]: o.get("value") for o in (data["data"].get("options") or [])}
    try:
        inputs = read_options(opts, club, dt.datetime.now(club_tz()).replace(tzinfo=None))
    except ValueError as exc:
        return _reply(str(exc))
    if _user_limited(uid or "?"):
        return _reply("You've planned a lot of routes in the last few minutes; "
                      "try again in a little while.")
    if webapp._rate_limited("discord") or webapp._site_quota_spent():
        return _reply("The planner is busy or has used today's routing allowance; "
                      "try again later.")
    plan_id = uuid.uuid4().hex[:8]
    _executor.submit(plan_and_post, plan_id, inputs, _app_id(data), data["token"], uid)
    return JSONResponse({"type": 5})           # "BikeRouteGen is thinking..."


def _rwgps_button(data: dict) -> Response:
    try:
        _, plan_id, opt = data["data"]["custom_id"].split(":")
        option = int(opt)
    except ValueError:
        return _reply("That button is broken.")
    with _lock:
        job = _plans.get(plan_id)
    if job is None or not 0 <= option < len(job["links"]):
        return _reply("That plan has expired (plans last 6 hours, or until the site "
                      "updates). Run /route again.")
    if not rwgps_ok():
        return _reply("Sending to Ride with GPS isn't set up right now.")
    if option in job["rwgps"]:
        return _reply(f"Already on Ride with GPS: {job['rwgps'][option]}", ephemeral=False)
    if _user_limited("rwgps:" + (_user_id(data) or "?")):
        return _reply("Too many uploads in a few minutes; try again shortly.")
    _executor.submit(send_and_post, plan_id, option, _app_id(data), data["token"])
    return JSONResponse({"type": 5})           # a new message, edited once it's uploaded

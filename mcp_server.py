"""MCP front-end: BikeRouteGen as tools Claude can call (a claude.ai custom connector).

A thin layer like `webapp.py`: every plan goes through `planner.plan_routes`, and a
plan is described with the same `webapp.build_results` the web page uses (cards,
GPX/TCX files, share-link payload). `asgi.py` mounts this at `/mcp/<MCP_SECRET>`
(Streamable HTTP) next to the Flask site.

Tools: plan_route and fit_workout_to_route (+ get_plan to poll a slow one), get_route_file, send_to_rwgps,
get_wind, get_conditions, list_past_routes, list_saved_starts. Outputs are small JSON: no maps, no base64; routes are
linked (share link, /download/ file URLs) instead.

Guards: the secret URL is the auth (OAuth is the later upgrade); plan_route and
send_to_rwgps go through the web app's rate limit and the site-wide ORS cap, so a
leaked URL can't drain the routing key. A running plan lives in memory; a finished one is
turned into a plain-data record (`_record`) that the other tools read, also kept in the
store for STORED_TTL_S when that's set up, so it outlives a deploy.
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

import requests
from dateutil import parser as dateparser
from pydantic import BaseModel, Field

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

import webapp
from windroute import conditions as cond
from windroute import cafes, cues, engine, existing, hours, planner, render, rwgps, store
from windroute import wind as windmod
from windroute import workout as workoutmod

PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://bikeroutegen.onrender.com").rstrip("/")
MIN_SECRET_LEN = 32
PLAN_WAIT_S = float(os.environ.get("MCP_PLAN_WAIT_S", "20"))   # then return a job id
PLAN_TTL_S = 6 * 3600
PLAN_MAX = 40
STORED_TTL_S = webapp.SHORT_TTL_S     # 7 days, like the plan's short link
INLINE_MAX_BYTES = 300_000
PLAN_ID = re.compile(r"^[0-9a-f]{8}$")
SAVED_START_KM = 0.3     # a route starting this close to a saved start is named after it
LOOKUP_WAIT_S = 12.0     # no form prefetch here: give the OSM traffic / service reads
                         # time on a cold start (well inside PLAN_WAIT_S + get_plan)
CLUB_JSON = Path(__file__).parent / "club" / "club.json"

_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-plan")
_lock = threading.Lock()
_plans: dict[str, dict] = {}        # plan id -> {"future", "created", "inputs", "view", ...}


def secret_ok(secret: str | None) -> bool:
    """A secret long and plain enough to be the whole auth (and a URL path part)."""
    return bool(secret) and len(secret) >= MIN_SECRET_LEN and secret.replace("-", "").replace(
        "_", "").isalnum()


def transport_security() -> TransportSecuritySettings:
    """Host / Origin checks for the MCP endpoint (env-overridable lists)."""
    hosts = os.environ.get("MCP_ALLOWED_HOSTS",
                           "bikeroutegen.onrender.com,localhost:*,127.0.0.1:*")
    origins = os.environ.get("MCP_ALLOWED_ORIGINS",
                             "https://claude.ai,https://www.claude.ai,https://claude.com,"
                             "https://www.claude.com,http://localhost:*,http://127.0.0.1:*")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[h.strip() for h in hosts.split(",") if h.strip()],
        allowed_origins=[o.strip() for o in origins.split(",") if o.strip()])


# --------------------------------------------------------------------------- #
# Saved starts: the club's starts (public, in the repo) + private ones from env
# --------------------------------------------------------------------------- #
def saved_starts() -> list:
    """[{name, short, lat, lng, source}]. The club's starts come from club/club.json;
    personal ones (a home address) from MCP_SAVED_STARTS on the host, never the repo:
    JSON `[{"name": "Home", "lat": .., "lng": ..}]` or `Home=41.5,-87.8;Work=...`."""
    out = []
    try:
        club = json.loads(CLUB_JSON.read_text(encoding="utf-8"))
        for s in club.get("starts", []):
            out.append({"name": s["name"], "short": s.get("short", ""), "lat": s["lat"],
                        "lng": s["lng"], "source": club.get("name", "club")})
    except (OSError, ValueError, KeyError):
        pass
    raw = os.environ.get("MCP_SAVED_STARTS", "").strip()
    if raw:
        try:
            items = json.loads(raw) if raw.startswith("[") else [
                {"name": k.strip(), "lat": v.split(",")[0], "lng": v.split(",")[1]}
                for k, v in (part.split("=", 1) for part in raw.split(";") if "=" in part)]
            for s in items:
                out.append({"name": str(s["name"]), "short": str(s.get("short", "")),
                            "lat": float(s["lat"]), "lng": float(s["lng"]),
                            "source": "saved"})
        except (ValueError, KeyError, IndexError, TypeError):
            webapp.app.logger.warning("MCP_SAVED_STARTS is not valid; ignored")
    return out


def find_start(text: str) -> dict | None:
    """A saved start matching `text` (name / short name, case-insensitive; then a
    unique substring match), or None."""
    t = text.strip().lower()
    starts = saved_starts()
    for s in starts:
        if t in (s["name"].lower(), s["short"].lower()):
            return s
    hits = [s for s in starts if t and (t in s["name"].lower() or s["name"].lower() in t)]
    return hits[0] if len(hits) == 1 else None


# --------------------------------------------------------------------------- #
# Plan jobs
# --------------------------------------------------------------------------- #
def _sweep_plans():
    now = time.time()
    with _lock:
        for k in [k for k, j in _plans.items() if now - j["created"] > PLAN_TTL_S]:
            _plans.pop(k, None)
        while len(_plans) > PLAN_MAX:
            _plans.pop(min(_plans, key=lambda k: _plans[k]["created"]))


def _run_plan(plan_id: str, inputs: dict) -> dict:
    """The background job: plan, then build files + cards like the web page."""
    past = _past_routes(inputs["avoid_recent"]) if inputs["avoid_recent"] else []
    result = planner.plan_routes(
        location=inputs["location"], location_label=inputs["label"],
        distance=inputs["distance"], unit=inputs["unit"], start=inputs["start"],
        ride_type=inputs["ride_type"], shapes=inputs["shapes"],
        ride_area=inputs["ride_area"], tolerance=inputs["tolerance"],
        speed=inputs["pace"], api_key=webapp._ors_key(None), n_alternatives=2,
        duration_min=inputs["duration_min"], cafe_stop=inputs["cafe_stop"],
        workout=inputs["workout"], lookup_wait_s=LOOKUP_WAIT_S,
        avoid_routes=[p["route"]["coords"] for p in past],
        max_path_pct=inputs["max_path_pct"])
    if inputs["avoid_recent"]:
        n = len(past)
        result.notes.append(
            f"recent: preferred roads not on your last {n} sent route{'s' * (n != 1)}"
            if n else "recent: no sent routes on file, so nothing to avoid")
    webapp.app.logger.info("mcp plan ok: %d ORS calls (process total %d); %s",
                           result.ors_calls, engine.ors_call_total(), result.timing_line())
    inputs["distance"] = round(result.distance, 1)
    result.notes[:] = planner.say_lookups(result.notes, {k: "loading" for k in result.missing})
    return {"result": result, "view": _view(plan_id, result, inputs)}


def _view(plan_id: str, result, inputs: dict) -> dict:
    return webapp.build_results(result, unit=inputs["unit"], ride_type=inputs["ride_type"],
                                pace=inputs["pace"], distance=inputs["distance"],
                                token=plan_id)


def _run_fit(plan_id: str, inputs: dict) -> dict:
    """The background job of fit_workout_to_route: no routing calls."""
    src = inputs["source"]
    if src["kind"] == "rwgps":
        c, surf = _read_rwgps(src["id"])
    elif src["kind"] == "file":
        c, surf = existing.from_file_text(src["text"]), False
    else:
        c, surf = existing.copy_of(src["route"]), src["surface_known"]
        c.names_known = src["route"].names_known
    lat, lng = c.coords[0]
    near = [s for s in saved_starts()
            if engine._haversine_km((lat, lng), (s["lat"], s["lng"])) <= SAVED_START_KM]
    label = inputs["label"] or (near[0]["name"] if near else None)
    result = planner.fit_route(c, inputs["start"], speed_mph=inputs["pace"],
                               workout=inputs["workout"], location_label=label,
                               ride_type=inputs["ride_type"],
                               lookup_wait_s=LOOKUP_WAIT_S, surface_known=surf)
    inputs["distance"] = round(c.distance_km / 1.609344, 1)
    result.notes[:] = planner.say_lookups(result.notes, {k: "loading" for k in result.missing})
    return {"result": result, "view": _view(plan_id, result, inputs)}


SEND_THE_FILE = ("Export it from Ride with GPS and send the GPX or TCX text instead "
                 "(gpx_text / tcx_text).")


def _read_rwgps(route_id: int):
    """(Candidate, surface known?) for a Ride with GPS route."""
    cfg = webapp._rwgps_config()
    if cfg is None:
        raise ValueError("Ride with GPS isn't set up on this site, so the link can't be "
                         "read. " + SEND_THE_FILE)
    try:
        data = rwgps.get_route(cfg[0], cfg[1], route_id, timeout=15)
    except rwgps.RwgpsError as exc:
        webapp.app.logger.warning("rwgps route %s: %s", route_id, str(exc)[:200])
        if any(f"HTTP {code}" in str(exc) for code in (401, 403, 404)):
            raise ValueError(f"Ride with GPS route {route_id} is private or doesn't exist, "
                             f"so it can't be read. " + SEND_THE_FILE) from None
        raise ValueError("Ride with GPS returned an error for that route. Try again, or: "
                         + SEND_THE_FILE) from None
    except requests.RequestException:
        raise ValueError("Couldn't reach Ride with GPS. Try again, or: "
                         + SEND_THE_FILE) from None
    return existing.from_rwgps(data), data.get("unpaved_pct") is not None


def _job(plan_id: str) -> dict | None:
    _sweep_plans()
    with _lock:
        return _plans.get(plan_id)


def _status(plan_id: str, job: dict) -> dict:
    """The tool answer for a job: running / error / the plan summary."""
    fut = job["future"]
    if not fut.done():
        return {"plan_id": plan_id, "status": "running",
                "message": "Still planning (outside services can be slow). "
                           "Call get_plan with this plan_id in about 10-15 seconds."}
    exc = fut.exception()
    if exc is not None:
        if isinstance(exc, (ValueError, RuntimeError)):
            msg = str(exc)[:300]
        else:
            webapp.app.logger.error("mcp plan failed: %r", exc)
            msg = ("Something went wrong building that plan; the routing or weather "
                   "service may be unavailable. Try again shortly.")
        return {"plan_id": plan_id, "status": "error", "error": msg}
    return _record(plan_id, job)["summary"]


# Stands in for a Ride with GPS link in the stored workout text, until there is one
LINK_SLOT = "ridewithgps.com/routes/0000000000"


def _record(plan_id: str, job: dict) -> dict:
    """A finished plan as plain data: its summary and, per option, the route, its files
    and names. Kept in the store; made again only when late road checks come in."""
    with job["lock"]:
        if "record" not in job:
            job["record"] = _make_record(plan_id, job)
            store.put_later({f"plan:{plan_id}": job["record"]}, STORED_TTL_S)
        return job["record"]


def _make_record(plan_id: str, job: dict) -> dict:
    out = job["future"].result()
    result, view, inputs = out["result"], out["view"], job["inputs"]
    options = []
    for i in range(len(result.options)):
        c, card = view["order"][i], view["routes"][i]
        options.append({
            "route": existing.to_dict(c), "rwgps_url": inputs["rwgps"].get(i, ""),
            "surface_known": "surface" not in result.unknown,
            "rw_name": card["rw_name"], "rw_desc": card["rw_desc"],
            "dlname": card["dlname"].rsplit(".", 1)[0],
            **{f: _course_text(result, c, card, f, inputs) for f in ("gpx", "tcx")},
            "linked_workout": workoutmod.intervals_text(
                c, result.wind, result.workout, result.speed_mph,
                route_name=card["rw_name"], route_link=LINK_SLOT,
                start_name=result.location_label)})
    return {"summary": _summary(plan_id, job), "options": options,
            "label": result.location_label,
            "ride_type": inputs["ride_type"], "start": inputs["start"]}


# --------------------------------------------------------------------------- #
# Road checks that weren't back in time: kept trying for, then put in the plan
# --------------------------------------------------------------------------- #
CHECK_NAMES = {"traffic": "speed_limits", "stops": "stops_lights_rail"}
CHECKS_LOADING = ("Some road checks are still being looked up in the background "
                  "(OpenStreetMap is slow). Call get_plan with this plan_id again in a "
                  "minute or two to get them.")
CHECKS_CAME_LATE = ("Road checks marked loaded_late came in after the routes were ranked and "
                    "are now filled in here. They're cached, so planning again will rank with "
                    "them.")
CHECKS_FAILED = ("OpenStreetMap didn't answer for the checks marked failed, so those are "
                 "unknown. Planning again later will ask again.")


def _late_states(job: dict) -> dict:
    """Lookup name -> loading / loaded_late / failed, for those not back in time."""
    return job.setdefault("late", {k: "loading" for k in job["future"].result()["result"].missing})


def _road_checks(late: dict, workout: bool) -> dict:
    out = {label: late.get(name, "loaded") for name, label in CHECK_NAMES.items()
           if name != "stops" or workout}
    seen = set(out.values())
    said = [m for state, m in (("loading", CHECKS_LOADING), ("loaded_late", CHECKS_CAME_LATE),
                               ("failed", CHECKS_FAILED)) if state in seen]
    if said:
        out["message"] = " ".join(said)
    return out


def _finish_checks(plan_id: str, job: dict):
    """Once a plan is done: keep trying for the lookups it's missing, and put them in it."""
    if job["future"].exception() is not None:
        return
    out = job["future"].result()
    with job["lock"]:
        if not _late_states(job):
            return

    def done(got, failed):
        with job["lock"]:
            planner.apply_late(out["result"], got, job["inputs"]["ride_type"])
            job["late"].update({k: "loaded_late" for k in got}, **{k: "failed" for k in failed})
            notes = out["result"].notes
            notes[:] = planner.say_lookups(notes, {k: "failed" for k in failed})
            out["view"] = _view(plan_id, out["result"], job["inputs"])
            old = job.pop("record", None)
            if old is not None:
                rec = _make_record(plan_id, job)
                for i, opt in enumerate(old["options"]):       # sent while we waited
                    if opt["rwgps_url"]:
                        _set_link(rec, i, opt["rwgps_url"])
                job["record"] = rec
                store.put_later({f"plan:{plan_id}": rec}, STORED_TTL_S)
    planner.finish_lookups(out["result"], done)


def _set_link(rec: dict, option: int, url: str):
    """Put an uploaded option's Ride with GPS link in the plan's record."""
    opt = rec["options"][option]
    opt["rwgps_url"] = url
    rec["summary"]["options"][option]["intervals_workout"] = (
        opt["linked_workout"].replace(LINK_SLOT, url))


def preload_starts():
    """Warm the road data around the saved starts (at startup on the host)."""
    return planner.preload_areas([(s["lat"], s["lng"]) for s in saved_starts()])


def _stored(plan_id: str) -> dict | None:
    """A plan from before the last deploy (or older than PLAN_TTL_S), from the store."""
    if not PLAN_ID.match(plan_id):
        return None
    rec = store.get(f"plan:{plan_id}")
    if not isinstance(rec, dict) or "options" not in rec:
        return None
    checks = rec["summary"].get("road_checks") or {}
    if "loading" in checks.values():            # the server restarted while still trying
        states = {k: "failed" if v == "loading" else v for k, v in checks.items()}
        rec["summary"]["road_checks"] = {**states, "message": CHECKS_FAILED}
        rec["summary"]["notes"] = planner.say_lookups(
            rec["summary"].get("notes") or [], {k: "failed" for k in planner.STATE_NOTES})
    return rec


def _cafe_dict(stop, when, route_km, ask) -> dict | None:
    if stop is None:
        return None
    out = {"name": stop.cafe.name, "distance_mi": round(stop.km / 1.609344, 1),
            "distance_km": round(stop.km, 1), "included_in_route": stop.included,
            "on_route": stop.on_route,
            "off_route_m": 0 if stop.on_route else round(stop.off_km * 1000),
            "detour_added_mi": round(stop.detour_km / 1.609344, 1),
            "arrive_about": f"{when + dt.timedelta(hours=stop.hours_in):%H:%M}",
            "opening_hours": stop.cafe.hours or "unknown"}
    said = []
    if stop.included:
        if stop.rerouted:
            said.append("the route was changed to go there; its distance, time and workout "
                        "steps include it")
    else:
        out["detour_if_visited_mi"] = round(stop.visit_km / 1.609344, 1)
        said.append("the route does NOT go there: detour_if_visited_mi is the extra "
                    "distance there and back" + ("" if stop.visit_measured
                                                 else " (estimated)"))
    part = stop.km / max(route_km, 0.1)
    if part > cafes.BEST_PART[1] and not ask.get("near_mi"):
        said.append(f"late in the ride ({part * 100:.0f}% of the way round): nothing better "
                    f"is on or near this route")
    end = hours.closes(stop.cafe.hours, when + dt.timedelta(hours=stop.hours_in))
    if end is None:
        said.append("opening hours aren't known: check before you go")
    else:
        out["closes_at"] = f"{end:%H:%M}" if end else None
    if said:
        out["note"] = "; ".join(said)
    return out


def _option_dict(i: int, opt_card: dict, c, result, inputs, share_url: str) -> dict:
    unit = inputs["unit"]
    wk = result.workout
    fit = c.workout_fit if wk is not None else None
    d = {
        "option": i, "name": opt_card.get("name") or opt_card["headline"],
        "role": opt_card["role"], "headline": opt_card["headline"],
        "shape": c.shape,
        "distance_mi": round(c.distance_km / 1.609344, 1),
        "distance_km": round(c.distance_km, 1),
        "elevation_gain_m": round(c.ascent_m), "elevation_gain_ft": round(c.ascent_m * 3.281),
        "est_time": opt_card["ride_time"],
        "wind": {"summary": opt_card["wind_line"], "verdict": opt_card["verdict"],
                 **(workoutmod.wind_shares(c, result.wind, result.speed_mph)
                    if result.wind.known else {})},
        "notes": opt_card["reasons"],
        "busy_road_pct": round(opt_card["hwy_pct"]),
        "gravel_pct": round(opt_card["gravel_pct"]),
        "bike_lane_pct": round(opt_card["lane_pct"]),
        "path_pct": round(c.path_frac * 100),
        "turns": opt_card["turns"],
    }
    if result.path_cap is not None and round(c.path_frac * 100) > round(result.path_cap * 100):
        d["over_path_limit"] = True
        d["path_note"] = c.path_why
    if result.duration_min:
        d["est_min"] = round(c.ride_hours * 60)
        d["time_error_min"] = round(c.ride_hours * 60 - result.duration_min)
        d["time_error_pct"] = round(c.time_error * 100, 1)
    if c.recent_frac is not None:
        d["recent_roads_pct"] = round(c.recent_frac * 100)
    if inputs.get("cafe_stop"):
        d["cafe"] = _cafe_dict(c.cafe, result.when, c.distance_km, inputs["cafe_stop"])
        if c.cafe is None:
            d["cafe_note"] = c.cafe_why or "none is mapped on or near this route"
    if wk is not None and wk.efforts:
        d["workout_fits"] = bool(fit and fit.fits)
        d["workout_fit"] = fit.strength if fit else "none"    # strong | weak | none
        if fit and fit.note:
            d["workout_note"] = fit.note
        d["efforts"] = [p.to_dict() for p in fit.placements] if fit and fit.fits else []
    d["intervals_workout"] = workoutmod.intervals_text(
        c, result.wind, wk, result.speed_mph, route_name=opt_card["rw_name"],
        route_link=inputs.get("rwgps", {}).get(i, ""), start_name=result.location_label)
    if unit == "km":
        d.pop("distance_mi")
    if "traffic" in result.unknown:            # not measured is null, never 0
        d["busy_road_pct"] = d["bike_lane_pct"] = d["path_pct"] = None
    if "surface" in result.unknown:
        d["gravel_pct"] = None
    if "climb" in result.unknown:
        d["elevation_gain_m"] = d["elevation_gain_ft"] = None
    return d


def _closest(result, order) -> list:
    """`PlanResult.closest_fits` for the tool answer: the change, the whole workout to
    resend, and the route it was placed on."""
    out = []
    for s in result.closest_fits:
        c = s["candidate"]
        i = next((k for k, o in enumerate(order[:len(result.options)]) if o is c), None)
        out.append({
            "kind": s["kind"], "change": s["change"], "workout": s["workout"],
            "fits_route": {"option": i, "name": c.name or c.label,
                           "distance_mi": round(c.distance_km / 1.609344, 1)},
            "workout_fit": s["fit"].strength,
            "efforts": [f"{p.label}: {p.direction} on {p.road or 'unnamed road'}, "
                        f"mi {p.start_km / 1.609344:.1f}-{p.end_km / 1.609344:.1f}, "
                        f"{abs(p.headwind_mph):.0f} mph "
                        f"{'headwind' if p.headwind_mph >= 0 else 'tailwind'}"
                        for p in s["fit"].placements]})
    return out


def _summary(plan_id: str, job: dict) -> dict:
    out = job["future"].result()
    result, view, inputs = out["result"], out["view"], job["inputs"]
    if "share_id" not in job:                      # one short link per plan
        job["share_id"] = webapp.store_short_link(
            webapp.share_fragment(view["payload"], selected=0))
    share_url = f"{PUBLIC_URL}/s/{job['share_id']}"
    n_opts = len(result.options)
    options = [_option_dict(i, view["routes"][i], view["order"][i], result, inputs, share_url)
               for i in range(n_opts)]
    w = view["wind"]
    warnings = []
    if result.wind.known and result.ranked:
        top = view["order"][0]
        lat, lng = top.coords[0]
        hours = max(1, math.ceil(top.ride_hours or 2.0))
        warnings = windmod.wind_warnings(windmod.hourly_forecast(lat, lng, result.when, hours))
    extra = {"reverse": result.reverse} if result.reverse is not None else {}
    if result.closest_fits:
        extra["closest_fits"] = _closest(result, view["order"])
    return {
        "plan_id": plan_id, "status": "done",
        "start": result.location_label, "when": view["when_str"],
        "pace_mph": round(result.speed_mph, 1), "ride_type": inputs["ride_type"],
        "wind_at_start": ({"from": w["from"], "from_deg": w["deg"], "mph": w["mph"],
                           "gust_mph": w["gust"], "time": w["when"]}
                          if w["known"] else None),
        "wind_warnings": warnings,
        "notes": view["warnings"] + view["notes"],
        "road_checks": _road_checks(_late_states(job), bool(
            result.workout is not None and result.workout.efforts)),
        "share_url": share_url,
        **extra,
        "options": options,
        "files": "get_route_file(plan_id, option, format) gives a GPX/TCX download link "
                 "(effort start/end course points included).",
    }


# Required on purpose: the server's clock is UTC on Render, and the forecast is in the
# START's local time, so "now" on the server would look up the wrong hour anywhere
# but in UTC. Claude knows the rider's date and time; it passes local wall-clock time.
START_TIME_DOC = ("Local wall-clock start time at the start point, ISO, e.g. "
                  "2026-12-19T09:00. Any UTC offset is ignored (the time is read as local "
                  "there). For 'right now', pass the rider's current local time.")


def _parse_start_time(text: str) -> str:
    """ISO / free text -> the planner's naive local time string. An offset is dropped,
    not converted: the time is the local wall-clock time at the start."""
    if not text or not str(text).strip():
        raise ValueError("start_time is required (local time at the start, ISO)")
    t = dateparser.parse(str(text))
    return t.replace(tzinfo=None).isoformat(timespec="minutes")


# --------------------------------------------------------------------------- #
# Tool input models
# --------------------------------------------------------------------------- #
class EffortIn(BaseModel):
    label: str = Field(description='Name shown on the workout and the head unit, e.g. "Tempo 1".')
    duration_min: float = Field(gt=0, le=180, description="Effort length in minutes.")
    target_pct_ftp: list[float] = Field(
        min_length=1, max_length=2, description="Power target as % of FTP, [low, high], e.g. [78, 83].")
    prefer: Literal["headwind", "any", "climb", "flat"] = Field(
        "headwind", description="Where to put it: into the headwind (default), anywhere straight, "
                                "on a climb, or on flat road.")
    cadence_rpm: int | None = Field(None, description="Optional cadence target for the step.")


class WorkoutIn(BaseModel):
    efforts: list[EffortIn] = Field(
        default_factory=list, description="Efforts in riding order. Empty = an endurance (Z2) ride.")
    warmup_min: float = Field(15, ge=0, description="No effort starts before this many minutes.")
    min_gap_min: float = Field(8, ge=0, description="Easy riding between efforts, minutes.")
    ftp_w: float | None = Field(None, description="FTP in watts (informational).")


class CafeStopIn(BaseModel):
    after_last_effort: bool = Field(True, description="Only stop once the workout is done.")
    near_mi: float | None = Field(None, gt=0, le=155, description="Roughly how far into the "
                                  "ride, miles (default: 45-75% of the way round).")


# --------------------------------------------------------------------------- #
# Server + tools
# --------------------------------------------------------------------------- #
mcp = MCPServer(
    "BikeRouteGen",
    instructions=(
        "Wind-smart cycling routes. plan_route returns a recommended route + alternatives "
        "for a start, distance (or ride time) and start time, ridden into the wind while fresh with the "
        "tailwind home. Pass a workout to place structured efforts (e.g. tempo into the "
        "headwind) on the route and get an Intervals.icu workout with distance-based steps "
        "matched to it. If the rider already has a route, use fit_workout_to_route; "
        "list_past_routes has the ones sent before. Plans "
        "take 5-40 s: if a tool says status 'running', call "
        "get_plan with its plan_id. Use get_conditions for "
        "temperature, rain, ice, daylight and the best time to start; get_wind is the quick "
        "wind-only check. Nothing is ever changed or uploaded unless asked: suggestions such "
        "as closest_fits are for the rider to choose from."),
)


@mcp.tool(description=(
    "Plan a wind-smart bike route. Returns plan_id and, for the recommended route and each "
    "alternative: distance, elevation, est. time, wind summary (headwind/tailwind share), "
    "road notes, effort placements (when a workout is given; `road_quality` good / ok / "
    "poor / unknown with a `road_note`: mention poor or unknown ones to the rider), an Intervals.icu workout "
    "text with distance steps that add up to the route, and a share link to view it on a "
    "map. When no route fits every effort, `closest_fits` lists up to 3 changed workouts "
    "that would fit: nothing was changed, so ask the rider which they want, then resend "
    "with that `workout` (fits_route.option null = on a route not among the options). "
    "If the answer has status 'running', call get_plan(plan_id) in ~10-15 s. road_checks says "
    "whether speed limits and stops were loaded, or are still loading (get_plan has them later)."))
def plan_route(
    start: Annotated[str, Field(description="Saved start name (see list_saved_starts), "
                                            "an address, or 'lat,lng'.")],
    start_time: Annotated[str, Field(description=START_TIME_DOC)],
    distance: Annotated[float | None, Field(gt=0, le=155, description="Ride distance in "
                                            "`unit`. Give this OR duration_min.")] = None,
    duration_min: Annotated[float | None, Field(ge=20, le=900, description="Ride time in "
        "minutes instead of a distance: routes are sized so the wind-adjusted time lands "
        "within ~5% (each option reports time_error_min / _pct).")] = None,
    unit: Annotated[Literal["mi", "km"], Field(description="Distance unit.")] = "mi",
    pace_mph: Annotated[float, Field(ge=5, le=30, description="Still-air average speed "
                                     "in mph (headwinds slow it, tailwinds speed it).")] = 17.0,
    ride_type: Annotated[Literal["road", "gravel", "mixed"],
                         Field(description="Surface preference.")] = "road",
    shapes: Annotated[list[Literal["loop", "lollipop", "rectangle", "out-and-back"]] | None,
                      Field(description="Route shapes to try (default loop, lollipop, "
                                        "rectangle).")] = None,
    ride_area: Annotated[str | None, Field(description="Ride out to quiet country first: "
                                           "'auto', a place, or a compass direction.")] = None,
    direction: Annotated[str | None, Field(description="Compass direction to head for "
                                           "(e.g. 'south'); same as ride_area=<direction>.")] = None,
    tolerance: Annotated[float, Field(ge=0, le=20, description="Free distance band in "
                                      "`unit` (no penalty within it).")] = 3.0,
    workout: Annotated[WorkoutIn | None, Field(description="Structured efforts to fit "
                                               "onto the route.")] = None,
    cafe_stop: Annotated[CafeStopIn | None, Field(description="Route past a cafe. Each "
        "option then has `cafe` (name, distance along the route, opening_hours or "
        "'unknown', arrival time; included_in_route false = the route doesn't go there and "
        "detour_if_visited_mi is the extra distance), or null with a cafe_note saying why.")] = None,
    avoid_recent: Annotated[int | None, Field(ge=1, le=10, description="Prefer roads not on "
        "the last N routes sent to Ride with GPS (wind still comes first). Each option then "
        "has recent_roads_pct.")] = None,
    max_path_pct: Annotated[float | None, Field(ge=0, le=100, description="Most of the ride "
        "to spend on separated bike paths, in percent (default: about 15 for road rides, no "
        "limit for gravel / mixed). Paths are kept, with a note, when the only way around "
        "them is busier roads. Options over it are left out, so there may be fewer; one "
        "that's kept anyway has over_path_limit and path_note (why).")] = None,
) -> dict[str, Any]:
    saved = find_start(start)
    if saved is not None:
        location, label = f"{saved['lat']},{saved['lng']}", saved["name"]
    else:
        location, label = start.strip(), None
    if not location:
        return {"status": "error", "error": "start is empty"}
    if (distance is None) == (duration_min is None):
        return {"status": "error", "error": "Give exactly one of distance or duration_min."}
    if duration_min is not None and duration_min / 60 * pace_mph > 155:
        return {"status": "error", "error": "That ride would be over 155 miles; shorten it."}
    wk = workout.model_dump() if workout is not None else None
    try:
        workoutmod.parse_workout(wk)                       # bad input: answer now
        when = _parse_start_time(start_time)
    except (ValueError, OverflowError) as exc:
        return {"status": "error", "error": str(exc)[:300]}
    if webapp._rate_limited("mcp"):
        return {"status": "error", "error": "Too many plans in a short time; wait a few "
                                            "minutes and try again."}
    if webapp._site_quota_spent():
        return {"status": "error", "error": "The site has used today's share of its free "
                                            "routing allowance; try again later."}
    pace = pace_mph if unit == "mi" else pace_mph * 1.609344   # planner reads `unit`s/h
    inputs = {"location": location, "label": label, "distance": distance, "unit": unit,
              "duration_min": duration_min,
              "start": when, "ride_type": ride_type,
              "shapes": shapes or ["loop", "lollipop", "rectangle"],
              "ride_area": ride_area or direction or None, "tolerance": tolerance,
              "pace": pace, "workout": wk, "rwgps": {},
              "avoid_recent": avoid_recent, "max_path_pct": max_path_pct,
              "cafe_stop": cafe_stop.model_dump() if cafe_stop is not None else None}
    return _submit(_run_plan, inputs)


def _submit(run, inputs: dict) -> dict:
    """Start a plan job, wait PLAN_WAIT_S for it, and answer with its result or
    status 'running'."""
    plan_id = uuid.uuid4().hex[:8]
    job = {"future": _executor.submit(run, plan_id, inputs), "created": time.time(),
           "inputs": inputs, "lock": threading.Lock()}
    with _lock:
        _plans[plan_id] = job
    _sweep_plans()
    job["future"].add_done_callback(lambda f: _finish_checks(plan_id, job))
    if store.enabled():             # keep it even if nobody asks again before a deploy
        job["future"].add_done_callback(
            lambda f: _record(plan_id, job) if f.exception() is None else None)
    try:
        job["future"].result(timeout=PLAN_WAIT_S)
    except concurrent.futures.TimeoutError:
        pass
    except Exception:
        pass                                               # reported by _status
    return _status(plan_id, job)


@mcp.tool(description=(
    "Fit a workout onto a route the rider ALREADY has (a Ride with GPS link, a GPX/TCX "
    "file, or an option from an earlier plan) without changing the route. Use this instead "
    "of plan_route when they name a route. Returns the same fields as plan_route: option 0 "
    "is the route as given, option 1 the same route in reverse, and `reverse` says whether "
    "reversing suits the workout or wind better. Null means not known for this route. Give "
    "exactly one of rwgps_url, gpx_text, tcx_text, past_route, or plan_id (+ option). A route that came "
    "from Ride with GPS keeps its own link; it is never uploaded again. If status is "
    "'running', call get_plan(plan_id)."))
def fit_workout_to_route(
    start_time: Annotated[str, Field(description=START_TIME_DOC)],
    rwgps_url: Annotated[str | None, Field(description="Ride with GPS route link or route "
                                           "number.")] = None,
    gpx_text: Annotated[str | None, Field(description="The text of a GPX file.")] = None,
    tcx_text: Annotated[str | None, Field(description="The text of a TCX file (better: it "
                                          "can carry road names).")] = None,
    plan_id: Annotated[str | None, Field(description="Or a plan_id from an earlier plan ...")] = None,
    option: Annotated[int, Field(ge=0, description="... and which option of it.")] = 0,
    past_route: Annotated[int | None, Field(gt=0, description="Or the id of a route from "
                                            "list_past_routes.")] = None,
    pace_mph: Annotated[float, Field(ge=5, le=30, description="Still-air average speed "
                                     "in mph.")] = 17.0,
    workout: Annotated[WorkoutIn | None, Field(description="Structured efforts, as in "
                                               "plan_route.")] = None,
) -> dict[str, Any]:
    given = [k for k, v in (("rwgps_url", rwgps_url), ("gpx_text", gpx_text),
                            ("tcx_text", tcx_text), ("plan_id", plan_id),
                            ("past_route", past_route)) if v]
    if len(given) != 1:
        return {"status": "error", "error": "Give exactly one of rwgps_url, gpx_text, "
                                            "tcx_text, plan_id or past_route."}
    wk = workout.model_dump() if workout is not None else None
    links, label, ride_type = {}, None, "road"
    try:
        workoutmod.parse_workout(wk)
        when = _parse_start_time(start_time)
        if rwgps_url:
            rid = existing.route_id(rwgps_url)
            source = {"kind": "rwgps", "id": rid}
            links = {0: f"https://ridewithgps.com/routes/{rid}"}
        elif past_route:
            past = store.get(f"route:{past_route}")
            if not past:
                return {"status": "error", "error": "No such past route; see "
                                                    "list_past_routes."}
            source = {"kind": "plan", "route": existing.from_dict(past["route"]),
                      "surface_known": past["surface_known"]}
            label, ride_type, links = past["start"], past["ride_type"], {0: past["url"]}
        elif plan_id:
            got = _option(plan_id, option)
            if isinstance(got, dict):
                return got
            rec, opt = got
            source = {"kind": "plan", "route": existing.from_dict(opt["route"]),
                      "surface_known": opt["surface_known"]}
            label, ride_type = rec["label"], rec["ride_type"]
            if opt["rwgps_url"]:
                links = {0: opt["rwgps_url"]}
        else:
            source = {"kind": "file", "text": gpx_text or tcx_text}
    except (ValueError, OverflowError) as exc:
        return {"status": "error", "error": str(exc)[:300]}
    if webapp._rate_limited("mcp"):
        return {"status": "error", "error": "Too many plans in a short time; wait a few "
                                            "minutes and try again."}
    return _submit(_run_fit, {"source": source, "label": label, "start": when, "unit": "mi",
                              "ride_type": ride_type, "pace": pace_mph, "workout": wk,
                              "rwgps": links})


@mcp.tool(description="The result of a plan_route or fit_workout_to_route call that answered status 'running' "
                      "(or any recent plan). When a plan's road_checks say 'loading', call this again "
                      "a minute or two later: the same routes come back with the checks filled in. "
                      "Plans are kept for 7 days.")
def get_plan(plan_id: Annotated[str, Field(description="plan_id from plan_route.")]) -> dict[str, Any]:
    job = _job(plan_id)
    if job is not None:
        return _status(plan_id, job)
    rec = _stored(plan_id)
    return rec["summary"] if rec else dict(NO_PLAN)


NO_PLAN = {"status": "error", "error": "Unknown or expired plan_id; plan again."}


def _option(plan_id: str, option: int):
    """(plan record, its option's record) for a finished plan, or an error dict."""
    job = _job(plan_id)
    if job is not None:
        st = _status(plan_id, job)
        if st.get("status") != "done":
            return st
        rec = _record(plan_id, job)
    else:
        rec = _stored(plan_id)
        if rec is None:
            return dict(NO_PLAN)
    if not 0 <= option < len(rec["options"]):
        return {"status": "error", "error": f"option must be 0-{len(rec['options']) - 1}"}
    return rec, rec["options"][option]


def _course_text(result, c, card, fmt: str, inputs) -> str:
    fit = c.workout_fit if result.workout is not None else None
    title = card["rw_name"]
    if fmt == "gpx":
        return render.gpx_text(c.coords, title,
                               webapp.workout_waypoints(fit, result.workout))
    pace = inputs["pace"]
    return cues.tcx_bytes(c.coords, c.eles, workoutmod.merged_cues(c, fit, result.workout),
                          name=title, start=result.when,
                          speed_kmh=pace if inputs["unit"] == "km" else pace * 1.609344
                          ).decode("utf-8")


@mcp.tool(description="A planned route as a GPX or TCX course file, with course points at "
                      "each workout effort's start and end (TCX also carries turn cues). "
                      "Returns a download URL on this server (valid ~1 hour); set inline "
                      "to also get the file text.")
def get_route_file(
    plan_id: Annotated[str, Field(description="plan_id from plan_route.")],
    option: Annotated[int, Field(ge=0, description="0 = recommended, 1+ = alternatives.")] = 0,
    format: Annotated[Literal["gpx", "tcx"], Field(description="File format.")] = "tcx",
    inline: Annotated[bool, Field(description="Also return the file's text.")] = False,
) -> dict[str, Any]:
    got = _option(plan_id, option)
    if isinstance(got, dict):
        return got
    _, opt = got
    data = opt[format].encode("utf-8")
    name = f"{plan_id}-{option}.{format}"
    (webapp.OUT_DIR / name).write_bytes(data)
    out = {"url": f"{PUBLIC_URL}/download/{name}",
           "filename": opt["dlname"] + "." + format,
           "bytes": len(data), "expires_in_min": webapp.MAX_AGE_S // 60}
    if inline:
        out["content"] = (data.decode("utf-8") if len(data) <= INLINE_MAX_BYTES
                          else None)
        if out["content"] is None:
            out["note"] = "File too large to inline; use the URL."
    return out


@mcp.tool(description="Upload a planned route (TCX with turn cues and effort course points) "
                      "to the Ride with GPS projects account and return its route URL, plus "
                      "the Intervals.icu workout text with that link. Only works when the "
                      "site has Ride with GPS set up.")
def send_to_rwgps(
    plan_id: Annotated[str, Field(description="plan_id from plan_route.")],
    option: Annotated[int, Field(ge=0, description="0 = recommended, 1+ = alternatives.")] = 0,
) -> dict[str, Any]:
    if webapp._rwgps_config() is None:
        return {"status": "error", "error": "Ride with GPS isn't set up on this site "
                                            "(RWGPS_API_KEY / RWGPS_AUTH_TOKEN)."}
    got = _option(plan_id, option)
    if isinstance(got, dict):
        return got
    rec, opt = got
    url = opt["rwgps_url"]
    note = ""
    if not url:
        if webapp._rate_limited("mcp-rwgps"):
            return {"status": "error", "error": "Too many uploads; wait a few minutes."}
        try:
            route = webapp.send_to_rwgps(opt["tcx"].encode("utf-8"), opt["rw_name"],
                                         opt["rw_desc"], opt["dlname"] + ".tcx")
        except webapp.RwgpsSendError as exc:
            return {"status": "error", "error": str(exc)}
        url, note = route["url"], route.get("note", "")
        job = _job(plan_id)
        if job is not None:                            # late road checks may have remade it
            rec = _record(plan_id, job)
            opt = rec["options"][option]
        _set_link(rec, option, url)                    # a second send returns this one
        store.put_later({f"plan:{plan_id}": rec}, STORED_TTL_S)
        _remember_sent(rec, opt, url)
    out = {"url": url, "intervals_workout": opt["linked_workout"].replace(
        LINK_SLOT, url.replace("https://", ""))}
    if note:
        out["note"] = note
    return out


# --------------------------------------------------------------------------- #
# Past routes: what this connector sent to Ride with GPS (needs the store)
# --------------------------------------------------------------------------- #
PAST_KEEP = 200
PAST_TTL_S = 2 * 365 * 24 * 3600


def _remember_sent(rec, opt, url):
    try:
        rid = existing.route_id(url)
    except ValueError:
        return
    store.put_later({f"route:{rid}": {
        "id": rid, "url": url, "name": opt["rw_name"], "start": rec["label"],
        "ride_start": rec["start"], "ride_type": rec["ride_type"],
        "sent": f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d}",
        "surface_known": opt["surface_known"], "route": opt["route"]}}, PAST_TTL_S)
    store.later(lambda: store.push("routes", str(rid), PAST_KEEP))


def _past_routes(n: int) -> list:
    """The last n sent routes, newest first ([] without a store)."""
    keys = [f"route:{r}" for r in store.newest("routes", n)]
    found = store.get_many(keys)
    return [found[k] for k in keys if k in found]


@mcp.tool(description="Routes this connector sent to Ride with GPS, newest first, to answer "
                      "'what have I ridden lately' or reuse one. To replan one for a new day "
                      "or workout, pass its id as fit_workout_to_route's past_route.")
def list_past_routes(
    limit: Annotated[int, Field(ge=1, le=30, description="How many.")] = 10,
) -> dict[str, Any]:
    if not store.enabled():
        return {"status": "error", "error": "Past routes aren't kept: this site has no "
                                            "storage set up."}
    if webapp._rate_limited("mcp-past"):
        return {"status": "error", "error": "Too many requests; wait a few minutes."}
    past = _past_routes(limit)
    if store.down():
        return {"status": "error", "error": "Couldn't reach the storage; try again in a "
                                            "minute (the server's log says why)."}
    return {"routes": [{
        "id": p["id"], "name": p["name"], "url": p["url"], "start": p["start"],
        "planned_for": p["ride_start"], "sent": p["sent"], "shape": p["route"]["shape"],
        "distance_mi": round(p["route"]["distance_km"] / 1.609344, 1)}
        for p in past]}


@mcp.tool(description="Hourly wind forecast at a point (speed, gusts, direction it blows "
                      "FROM) from a start time, to decide indoor vs outdoor or the best hour "
                      "without planning a route.")
def get_wind(
    start_time: Annotated[str, Field(description=START_TIME_DOC)],
    lat: Annotated[float | None, Field(ge=-90, le=90, description="Latitude.")] = None,
    lng: Annotated[float | None, Field(ge=-180, le=180, description="Longitude.")] = None,
    start: Annotated[str | None, Field(description="Or a saved start name instead of "
                                       "lat/lng.")] = None,
    hours: Annotated[int, Field(ge=1, le=24, description="Hours to cover.")] = 6,
) -> dict[str, Any]:
    if start:
        s = find_start(start)
        if s is None:
            return {"status": "error", "error": f"No saved start matches {start!r}."}
        lat, lng = s["lat"], s["lng"]
    if lat is None or lng is None:
        return {"status": "error", "error": "Give lat and lng, or a saved start name."}
    try:
        when_s = _parse_start_time(start_time)
    except (ValueError, OverflowError) as exc:
        return {"status": "error", "error": str(exc)[:200]}
    when = dt.datetime.fromisoformat(when_s)
    rows = windmod.hourly_forecast(lat, lng, when, hours)
    try:                                   # a plan from here usually follows: warm the
        planner.prefetch_area(lat, lng, 60.0, exact=True)   # road lookups for it now
    except Exception:
        pass
    if not rows:
        return {"status": "error", "error": "Couldn't fetch a wind forecast for that "
                                            "place and time."}
    for r in rows:
        r["from"] = engine.compass_label(r["from_deg"])
    return {"lat": round(lat, 4), "lng": round(lng, 4), "units": "mph, local time",
            "warnings": windmod.wind_warnings(rows), "hourly": rows}


@mcp.tool(description=(
    "Full riding conditions at a point, and the best time to ride. Hourly temperature, "
    "feels-like, chance and amount of precipitation, wind, gusts and direction from "
    "start_time, plus sunrise / sunset and warnings (gusts, strong wind, cold, rain, "
    "possible ice, finishing after sunset). Pass ride_min to also get `best_starts`: "
    "up to 5 good daylight start times from start_time to the end of `until` (up to 7 days), "
    "each with a score, rain amount (precip_in) and one-line reason; when none is good the list "
    "is empty and `note` says why. Use this for 'when should I ride' and 'is it safe outside'; get_wind "
    "is the quick wind-only version. Units: F, mph, inches, local time."))
def get_conditions(
    start_time: Annotated[str, Field(description=START_TIME_DOC)],
    lat: Annotated[float | None, Field(ge=-90, le=90, description="Latitude.")] = None,
    lng: Annotated[float | None, Field(ge=-180, le=180, description="Longitude.")] = None,
    start: Annotated[str | None, Field(description="Or a saved start name instead of "
                                       "lat/lng.")] = None,
    hours: Annotated[int, Field(ge=1, le=48, description="Hourly rows to return.")] = 12,
    ride_min: Annotated[float | None, Field(ge=10, le=900, description="Ride length in "
                                            "minutes: adds best_starts, and the warnings "
                                            "then cover just that ride.")] = None,
    until: Annotated[str | None, Field(description="Last date to consider for best_starts, "
                                       "YYYY-MM-DD (default: the date of start_time).")] = None,
    gust_limit_mph: Annotated[float, Field(gt=0, description="Warn at gusts of this.")] = 30,
    wind_limit_mph: Annotated[float, Field(gt=0, description="Warn at sustained wind of "
                                           "this.")] = 20,
    feels_limit_f: Annotated[float, Field(description="Warn when it feels colder than "
                                          "this.")] = 35,
    rain_limit_pct: Annotated[float, Field(gt=0, le=100, description="Warn at this chance "
                                           "of rain. 0.05 in or more over the ride "
                                           "warns at any chance.")] = 50,
    allow_dark: Annotated[bool, Field(description="Let best_starts include rides that begin "
                                      "before sunrise or end after sunset.")] = False,
) -> dict[str, Any]:
    if start:
        s = find_start(start)
        if s is None:
            return {"status": "error", "error": f"No saved start matches {start!r}."}
        lat, lng = s["lat"], s["lng"]
    if lat is None or lng is None:
        return {"status": "error", "error": "Give lat and lng, or a saved start name."}
    try:
        begin = dt.datetime.fromisoformat(_parse_start_time(start_time))
        last_day = (dateparser.parse(until).date() if until else begin.date())
    except (ValueError, OverflowError) as exc:
        return {"status": "error", "error": str(exc)[:200]}
    days = (last_day - begin.date()).days
    if not 0 <= days < cond.MAX_RANGE_DAYS:
        return {"status": "error", "error": f"`until` must be from the start date to "
                                            f"{cond.MAX_RANGE_DAYS - 1} days after it."}
    if webapp._rate_limited("mcp-conditions"):
        return {"status": "error", "error": "Too many requests; wait a few minutes."}
    try:
        fc = cond.get_forecast(lat, lng)
    except (requests.RequestException, ValueError, KeyError) as exc:
        webapp.app.logger.warning("conditions forecast failed: %s", type(exc).__name__)
        return {"status": "error", "error": "Couldn't fetch the forecast. Try again shortly."}
    lim = cond.Limits(gust_limit_mph, wind_limit_mph, feels_limit_f, rain_limit_pct)
    end = begin + dt.timedelta(minutes=ride_min) if ride_min else begin + dt.timedelta(hours=hours)
    rows = fc.during(begin, begin + dt.timedelta(hours=hours))
    if not rows:
        return {"status": "error", "error": "The forecast doesn't reach that time (it covers "
                                            "about 8 days ahead)."}

    def shown(r):
        return {"time": f"{r['time']:%Y-%m-%dT%H:%M}", "temp_f": round(r["temp_f"]),
                "feels_f": round(cond._feels(r)), "precip_pct": r["precip_pct"],
                "precip_in": r["precip_in"], "wind_mph": round(r["wind_mph"]),
                "gust_mph": round(r["gust_mph"] or 0),
                "from": engine.compass_label(r["from_deg"] or 0)}
    out = {"lat": round(lat, 4), "lng": round(lng, 4), "units": "F, mph, inches, local time",
           "sun": {f"{d}": {"sunrise": f"{fc.sun[d][0]:%H:%M}", "sunset": f"{fc.sun[d][1]:%H:%M}"}
                   for d in sorted({r["time"].date() for r in rows}) if d in fc.sun},
           "warnings": list(cond.problems(fc, begin, end, lim, daylight=bool(ride_min)).values()),
           "hourly": [shown(r) for r in rows]}
    if ride_min:
        last = dt.datetime.combine(last_day, dt.time(23, 59))
        best = cond.best_windows(fc, ride_min, begin, last, lim, allow_dark=allow_dark)
        if not best:
            out["note"] = cond.why_none(fc, ride_min, begin, last, lim, allow_dark)
        out["best_starts"] = [
            {"rank": k + 1, "start": f"{w['start']:%Y-%m-%dT%H:%M}", "finish": f"{w['end']:%H:%M}",
             "score": w["score"], "precip_in": w["precip_in"], "reason": w["reason"],
             "warnings": list(w["problems"])} for k, w in enumerate(best)]
    return out


@mcp.tool(description="Saved start points usable as plan_route's `start` (the club's starts "
                      "plus the rider's own).")
def list_saved_starts() -> dict[str, Any]:
    return {"starts": [{"name": s["name"], "short": s["short"] or None,
                        "lat": s["lat"], "lng": s["lng"], "source": s["source"]}
                       for s in saved_starts()]}

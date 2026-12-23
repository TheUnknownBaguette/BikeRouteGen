"""Shared planning pipeline — the orchestration every front-end calls.

`plan_routes` runs the full sequence the CLI used to inline (geocode -> wind ->
ride-area staging -> generate candidates -> surface refine -> corrections ->
evaluate -> pick options) and returns a `PlanResult` with NO printing and NO file
writing. The CLI and the web app each call it and present the result their own way,
so the logic lives in exactly one place (the project's design rule: front-ends are
thin layers over engine + render, never reimplementing the pipeline).

Status messages that the pipeline used to print (surface refine, corrections,
ride-area outcome) are returned as plain strings in `PlanResult.notes` for the
front-end to display however it likes.
"""
from __future__ import annotations

import bisect
import concurrent.futures
import functools
import contextvars
import datetime as dt
import logging
import threading
import time
from dataclasses import dataclass, field, replace

import requests
from dateutil import parser as dateparser

from . import engine, exposure, surface, zones, regions, learn, naming
from . import cafes as cafes_mod
from . import existing
from . import recent
from . import workout as workout_mod
from .club import OWN_START
from .corrections import CorrectionCache

SURFACE_DISAGREE = 0.10   # |ORS unpaved - OSM unpaved| above this -> flag a route
LOW_COVERAGE_FRAC = 0.25  # below this share of the route OSM-surface-tagged -> low confidence


@dataclass
class PlanResult:
    """Everything a front-end needs to present a plan, computed, no I/O done."""
    location_label: str
    when: dt.datetime
    wind: engine.Wind
    zone: dict | None
    ranked: list                 # list[engine.Candidate], best-first
    options: list                # list[engine.RouteOption], recommendation first
    notes: list = field(default_factory=list)   # surface/corrections/ride-area status lines
    surface_mode: str = "ors"    # "ors" | "osm" | "both"
    region: "regions.RegionProfile | None" = None   # terrain archetype (when classify=True)
    data_confidence: str = "ok"  # "ok" | "low" | "ors-baseline" (Task 5 degradation)
    ors_calls: int = 0           # ORS directions calls this plan made (best-effort; Task C2)
    timings: dict = field(default_factory=dict)  # stage -> seconds, in pipeline order + "total"
    workout: "workout_mod.Workout | None" = None  # the parsed workout (None = none given)
    speed_mph: float = engine.DEFAULT_RIDE_SPEED_MPH  # the still-air pace planned at
    distance: float | None = None      # distance planned at, in the caller's unit
    duration_min: float | None = None  # the ride time asked for (plan by time)
    closest_fits: list = field(default_factory=list)   # workout.closest_fits, when no
                                       # route fits every effort: changes that would
    unknown: frozenset = frozenset()   # what couldn't be read off an existing route:
                                       # "traffic" | "surface" | "climb" (`fit_route`)
    missing: dict = field(default_factory=dict)   # road lookups that weren't back in time:
                                       # name -> a call that reads it (`finish_lookups`)
    target_km: float | None = None     # what the routes were sized to (None: `fit_route`)
    path_cap: float | None = None      # the path share routes should stay under, if any
    reverse: dict | None = None        # `fit_route`: how riding it the other way compares

    def timing_line(self) -> str:
        """'geocode 0.31s, wind 1.20s, ... total 6.42s' for logs."""
        return ", ".join(f"{k} {v:.2f}s" for k, v in self.timings.items())


class _Stopwatch:
    """Wall-clock per pipeline stage. `lap(name)` books the time since the last lap
    to `name` (adding to it if the stage comes up twice)."""

    def __init__(self):
        self.t0 = self.last = time.perf_counter()
        self.laps: dict = {}

    def lap(self, name):
        now = time.perf_counter()
        self.laps[name] = self.laps.get(name, 0.0) + now - self.last
        self.last = now

    def result(self):
        return {**self.laps, "total": time.perf_counter() - self.t0}


def _own_context(fn):
    """Run `fn` in its own copy of the context, so what it sets there (`ors_deadline`) ends
    with it instead of reaching the thread's next job."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        return contextvars.copy_context().run(fn, *args, **kwargs)
    return run


@_own_context
def plan_routes(location, distance=None, unit="mi", start="now", ride_type="road",
                shapes=("loop", "lollipop", "rectangle"), surface_source="ors",
                ride_area=None, tolerance=3.0, candidates=10, corrections=True,
                corrections_file=None, api_key=None, n_alternatives=2,
                location_label=None, classify=False, refine=False,
                speed=None, near=None, fast_roads=True, club=None,
                club_start=None, service_roads=True, wind_exposure=True,
                workout=None, lookup_wait_s=None, open_country=True,
                duration_min=None, cafe_stop=None, avoid_routes=None,
                max_path_pct=None) -> PlanResult:
    """Run the full planning pipeline and return a `PlanResult` (no printing/files).

    `service_roads` checks the routes' unnamed stretches against OSM for parking
    aisles, driveways and service roads (one small Overpass read) and penalizes them.
    `fast_roads` looks up OSM speed limits / lane counts to penalize fast roads
    (one Overpass read, skipped quietly if it fails). `wind_exposure` weights the
    wind by land cover (one image of the ride area; town and woods shelter you), so
    headwind legs through town and tailwind legs in the open score better. `shapes` may be a comma string ("loop,rectangle") or a sequence. `start` is
    "now" or a parseable date string. `speed` is your still-air pace in `unit`s
    per hour (default 17 mph; slowed by headwinds, sped up by tailwinds): it times
    the ride so each route is scored on the wind it meets along the way. `near`
    = (lat, lng) of the area the rider was looking at, so a typed address with no
    town ("233 S Wacker") resolves locally. Raises
    on hard failures (bad location, no routes, missing API key) for the front-end
    to surface.

    `club` (a `club.Club`) + `club_start` (one of its start ids) plan in club mode:
    the ride starts at that club start (`location` is ignored), about half the
    candidates leave town on the club's exits ("club loop"), and every route earns
    the club-roads bonus for its in-town riding on the club's roads.
    `club_start="own"` starts at `location` instead: inside the club's town area the
    routes still earn the club-roads bonus (no exits or club routes: those start at
    the club starts); anywhere else it's a plain plan.

    `lookup_wait_s` (None = FAST_WAIT_S / SERVICE_WAIT_S) is how long, once the routes
    are ready, to wait for the OSM speed-limit and service-road reads. The web form
    keeps it short (it prefetches); a caller with time to spare and no prefetch (the
    MCP tools) waits longer so a cold start still gets the traffic data.

    `open_country` favors getting out of town: routes earn a bonus for their share in
    open country, and when a heading off the wind reaches clearly more of it, a few
    candidates go that way. Read off the `wind_exposure` land-cover map, so it needs
    that on. Candidates aren't re-aimed when the rider picked a `ride_area` or a club
    start (its exits already lead out of town).

    `duration_min` plans by time instead of `distance` (give exactly one): distances are
    chosen so the ride, at your pace in the forecast wind, takes about that long. Routes
    more than TIME_TOLERANCE off rank lower, and `Candidate.time_error` says how far off
    each is. Costs at most TIME_RETRIES extra candidates' routing calls.

    `cafe_stop` ({"after_last_effort": bool, "near_mi": number}) asks for a cafe on the
    way (`cafes.py`): routes that pass one come first, and a shown route with one just off
    the line is re-routed past it (one routing call each). `Candidate.cafe` is the stop.

    `avoid_routes` (lists of (lat, lng): recent rides) prefers roads not on them
    (`recent.py`), as a tie-break next to the wind. `Candidate.recent_frac` is the share
    repeated.

    `max_path_pct` is the most of the ride to spend on separated paths (default: 15 for a
    road ride, no limit otherwise). When few candidates keep to it, some more are routed
    with a road profile. It gives way to traffic: with only busier roads as the way off the
    path, the path stays and a note says so.

    `workout` (a dict, see `windroute.workout`) fits structured efforts onto each
    route: routes that fit every effort rank first, a better fit ranks higher, and
    each route carries `workout_fit` (placements). No efforts (None or
    `efforts: []`) leaves the ranking exactly as without it.
    """
    workout = workout_mod.parse_workout(workout)      # bad input fails before any lookup
    own = club is not None and club_start == OWN_START
    if club is not None and not own:
        st = club.start(club_start) or club.starts[0]
        club_start = st["id"]
        location, location_label = f"{st['lat']},{st['lng']}", st["name"]
    ride_type = ride_type.lower().strip()
    if isinstance(shapes, str):
        shape_list = [s.strip().lower() for s in shapes.split(",") if s.strip()]
    else:
        shape_list = [str(s).strip().lower() for s in shapes if str(s).strip()]
    to_km = 1.609344 if unit.lower().startswith("mi") else 1.0
    for text, what in ((location, "start"), (ride_area, "ride area"), (start, "start time")):
        engine.check_length(text, what)
    cafe_ask = cafes_mod.parse_ask(cafe_stop)
    if (distance is None) == (duration_min is None):
        raise ValueError("Give either a distance or a ride time, not both.")
    if duration_min is not None:
        if not MIN_DURATION_MIN <= duration_min:
            raise ValueError(f"Ride time must be at least {MIN_DURATION_MIN:.0f} minutes.")
        distance = (duration_min / 60.0
                    * (speed or engine.DEFAULT_RIDE_SPEED_MPH * 1.609344 / to_km))
    target_km = distance * to_km
    if target_km > engine.MAX_RIDE_KM:            # before any lookups start
        raise ValueError(f"Rides are limited to {engine.MAX_RIDE_KM:.0f} km "
                         f"({engine.MAX_RIDE_KM / 1.609344:.0f} mi). Shorten the ride.")
    tolerance_km = tolerance * to_km
    if max_path_pct is not None and not 0 <= max_path_pct <= 100:
        raise ValueError("max_path_pct must be 0-100.")
    path_cap = (max_path_pct / 100.0 if max_path_pct is not None
                else engine.scoring.PATH_SHARE_FREE_FRAC if ride_type == "road" else None)
    speed_mph = (speed * to_km / 1.609344 if speed
                 else engine.DEFAULT_RIDE_SPEED_MPH)
    when = (dt.datetime.now().replace(minute=0, second=0, microsecond=0)
            if str(start).lower() == "now" else dateparser.parse(start))

    notes: list = []
    sw = _Stopwatch()
    naming.preload()                           # load the place list while we fetch
    lat, lng, label = engine.geocode(location, near=near)
    club_center = None                        # club plan from the rider's own address:
    if own:                                   # club roads only count in town
        if club.in_town(lat, lng):
            club_center = (lat, lng)
            notes.append("club roads: this start is in town, so routes still lean "
                         "toward the club's roads (the club's exits start at the club "
                         "starts, so they aren't used from here)")
        else:
            club = None
    num = engine.missing_house_number(location, label)
    if num and not location_label:
        notes.append(f"start: couldn't find house number {num} on the map, so this "
                     f"starts from {label.split(',')[0]} (approximate). For an exact "
                     f"start, drop a pin on the map.")
    if location_label:                    # caller picked an exact point; keep its name
        label = location_label
    # The speed-limit lookup only needs the start and the ride's reach, so it runs
    # in the background while the wind and the routes are fetched.
    fast_job = _start_fast_roads(lat, lng, target_km) if fast_roads else None
    # The terrain read (classify, below) doesn't need the wind either, so it starts
    # now and runs alongside the forecast fetch.
    region_job = (_background.submit(regions.classify_region, (lat, lng))
                  if classify else None)
    # Land cover for wind exposure: one ~1 s image, also independent of the wind.
    exposure_job = (_background.submit(exposure.exposure_for, lat, lng, target_km)
                    if wind_exposure else None)
    cafe_job = (_background.submit(cafes_mod.cafes_near, lat, lng, target_km / 2.0)
                if cafe_ask is not None else None)
    sw.lap("geocode")
    wind = engine.get_wind(lat, lng, when, radius_km=target_km)
    if not wind.known:
        notes.append("wind: couldn't fetch a forecast for this location — planned "
                     "without a wind line (routes ranked on surface, traffic, and "
                     "shape).")
    elif wind.field is not None:
        note = _wind_change_note(wind, lat, lng, when, target_km / (speed_mph * 1.609344))
        if note:
            notes.append(note)

    # Step 0 (Task 1): classify the surrounding terrain so later steps can adapt.
    # Off by default and DELIBERATELY does not feed scoring/zone weights yet — that
    # wiring is Task 2, gated so grid-farmland stays byte-identical. For now it only
    # computes + surfaces the archetype (a note + PlanResult.region).
    sw.lap("wind")
    region = None
    archetype = None
    if region_job is not None:
        try:
            region = _lookup(region_job, REGION_WAIT_S)     # structured; front-ends render it
            archetype = region.archetype
        except concurrent.futures.TimeoutError:             # finishes into the cache
            notes.append("terrain: the terrain check didn't come back in time, so this "
                         "plan uses the standard settings")
        sw.lap("classify")                  # only the wait left after the wind fetch

    # Archetype-keyed tuning (Task 2): route-score weights, loop geometry, and the
    # default shape set adapt to the terrain. When classify is off, archetype is
    # None and every *_for(None) returns the grid-farmland baseline, so behaviour
    # (and the grid-farmland row) is byte-identical to before.
    weights = engine.weights_for(archetype, ride_type)
    loop_geom = engine.loop_geom_for(archetype)
    shape_list = engine.shapes_for(archetype, shape_list)
    if club is not None:
        weights = replace(weights, w_club=club.weight,
                          w_club_country=club.country_weight)
    if not open_country:
        weights = replace(weights, w_country=0.0)
    if max_path_pct is not None:
        weights = replace(weights, w_path_share=engine.scoring.W_PATH_SHARE,
                          path_share_free_frac=path_cap)
    if club is not None and not own:
        mixed = []                                # club loops alternate with the rest
        for s in shape_list:
            mixed += ["club loop", s]
        shape_list = mixed
    if archetype and archetype not in ("grid-farmland", "unknown"):
        notes.append(f"terrain: tuning for {archetype} "
                     f"(shapes: {', '.join(shape_list)})")

    # Region-aware tuning validation (Task 8): if the trip history `learn` analysed
    # came from a different terrain than this start, warn — the weights may be off
    # here. Analysis + review only: nothing is retuned automatically.
    if region is not None:
        trained = learn.load_training_region()
        mismatch = learn.region_mismatch_note(
            (trained or {}).get("training_archetype"), archetype)
        if mismatch:
            notes.append(mismatch)

    zone = None
    if ride_area:
        zone, note = _resolve_ride_area(ride_area, lat, lng, target_km, archetype)
        if note:
            notes.append(note)
        if zone:
            shape_list = shape_list + ["staging"]
        sw.lap("ride_area")

    # Aim the candidates where the forecast wind is best ridden: into the wind
    # when it holds, but e.g. tailwind-out when it's going to die before you'd
    # turn for home. A steady wind aims exactly into it, as before.
    aim = wind.into_wind_bearing
    if wind.known and wind.field is not None:
        aim = engine.best_aim_bearing(wind.field, lat, lng, target_km, speed_mph,
                                      wind.into_wind_bearing)
        if abs((aim - wind.into_wind_bearing + 180) % 360 - 180) >= 45:
            notes.append(f"wind: the forecast changes enough during the ride that "
                         f"heading {engine.compass_label(aim)} first works better "
                         f"than straight into the current "
                         f"{engine.compass_label(wind.direction_from_deg)} wind.")

    country = None
    if open_country and exposure_job is not None and not ride_area and (club is None or own):
        try:
            emap = exposure_job.result(timeout=EXPOSURE_WAIT_S)
        except Exception:                      # slow or failed: aim on the wind alone
            emap = None
        if emap is not None:
            country = engine.country_aim_bearing(emap, lat, lng, target_km, aim)
        if country is not None:
            notes.append(f"open country: a few of the routes head "
                         f"{engine.compass_label(country)}, where the town ends sooner "
                         f"than it does into the wind")
        sw.lap("country")

    engine.routing.ors_deadline.set(time.monotonic() + engine.routing.ORS_PLAN_WAIT_S)
    ors_start = engine.ors_call_total()           # count this plan's routing calls (Task C2)
    lost: list = []                               # routes the service was too busy to send
    cands = engine.generate_candidates(
        lat, lng, target_km, ride_type, api_key, n=candidates, lost=lost,
        shapes=shape_list, into_wind_bearing=aim, zone=zone,
        loop_geom=loop_geom, country_bearing=country,
        club_exits=club.exits_for(club_start) if club is not None and not own else None)
    again = dict(lat=lat, lng=lng, ride_type=ride_type, api_key=api_key,
                 into_wind_bearing=aim, zone=zone, loop_geom=loop_geom, lost=lost,
                 club_exits=(club.exits_for(club_start)
                             if club is not None and not own else None))
    if path_cap is not None:
        cands = cands + _less_path_candidates(cands, path_cap, n_alternatives, target_km,
                                              shape_list, again)
    if duration_min is not None:
        cands = cands + _retime_candidates(cands, wind, speed_mph, duration_min, target_km,
                                           again, path_cap)
    if club is not None:
        mine = ([] if own
                else club.library_candidates(club_start, target_km, tolerance_km))
        if mine:
            cands += mine
            notes.append(f"club routes: {len(mine)} of the club's own routes from here "
                         f"fit this distance (loops counted both ways round), scored "
                         f"alongside the new routes")
        for c in cands:
            club.score_fields(c, club_start, center=club_center)
    # Service roads / parking lots: one small OSM read along the routes' unnamed
    # stretches, running while the surface + traffic steps below go on.
    service_job = (_background.submit(surface.service_roads_for, cands)
                   if service_roads and cands else None)
    service_t0 = time.perf_counter()
    sw.lap("routes")

    mode = surface_source.lower()
    coverage = None
    osm_src = None                                # kept so refinement can re-classify
    if mode == "osm":
        note, coverage, osm_src = _apply_osm_surface(cands)
        notes.append(note)
    elif mode == "both":
        note, coverage, osm_src = _compare_surface(cands)
        notes.append(note)

    # Optional regional surface providers (Task 5): OSM above is the universal
    # baseline; these augment it only where their admin boundary applies, so adding
    # one changes nothing outside its region. None are shipped by default.
    for prov in surface.regional_providers_for(lat, lng):
        try:
            pnote = prov.refine(cands)
        except Exception as exc:                 # a flaky regional source must not sink a plan
            pnote = f"{prov.name} unavailable ({exc}); kept baseline"
        if pnote:
            notes.append(f"surface[{prov.name}]: {pnote}")
    sw.lap("surface")

    # Fast / multi-lane roads from OSM speed limits and lanes (GAME_PLAN item 4).
    # Optional: a slow or failed lookup leaves the ranking on ORS road class alone.
    fast_src = None
    missing: dict = {}                    # what `finish_lookups` should keep trying for
    if fast_roads:
        note, fast_src = _apply_fast_roads(cands, fast_job,
                                           wait_s=lookup_wait_s)
        if fast_src is None:
            missing["traffic"] = _traffic_read(cands)
        if note:
            notes.append(note)
        sw.lap("traffic")                   # the wait left on the background lookup

    service_src = None
    if service_job is not None:
        note, service_src = _apply_service_roads(
            cands, service_job, ride_type,
            wait_s=max(0.5, max(SERVICE_WAIT_S, lookup_wait_s or 0)
                       - (time.perf_counter() - service_t0)))
        if service_src is None:
            missing["service"] = lambda: surface.service_roads_for(cands)
        if note:
            notes.append(note)
        sw.lap("service")

    # Graceful degradation: when surface data is thin, say so rather than returning
    # a confidently-wrong gravel estimate.
    data_confidence, conf_note = _surface_confidence(mode, coverage)
    if conf_note:
        notes.append(conf_note)

    corr_cache = None                            # kept so refinement applies the same notes
    if corrections:
        note, corr_cache = _apply_corrections(cands, corrections_file)
        if note:
            notes.append(note)
        sw.lap("corrections")

    # Volume-first busy reframe (Task 4a): when adapting to terrain, normalize the
    # arterial penalty against the corridor's *unavoidable* arterial level (the
    # quietest candidate's busy fraction), so a region whose quietest roads are
    # still somewhat busy doesn't tank every route. Off (0.0) by default ->
    # absolute penalty, byte-identical.
    busy_baseline = 0.0
    if classify and cands:
        busy_baseline = min(c.busy_frac for c in cands)
        if busy_baseline > engine.BUSY_FREE_FRAC:
            notes.append(f"busy: arterials look hard to avoid here "
                         f"(~{busy_baseline * 100:.0f}% unavoidable); scoring the "
                         f"quietest available rather than penalizing all routes.")

    if exposure_job is not None:
        wind = _with_exposure(wind, exposure_job, notes)
        sw.lap("exposure")
    ridden = recent.cells(avoid_routes) if avoid_routes else set()

    # light wind: the line matters less, turns and busy roads more (the same for all routes)
    ride_h = target_km / (max(1.0, speed_mph) * 1.609344)
    weights = engine.scoring.for_light_wind(
        weights or engine.scoring.weights_for(None, ride_type),
        engine.scoring.calmness(wind, lat, lng, ride_h))
    simpler = [False]                    # is there a simple route that will do?

    def score(routes):
        """`engine.evaluate` plus this plan's own terms, best first."""
        out = engine.evaluate(routes, wind, ride_type, target_km, tolerance_km,
                              weights=weights, busy_baseline=busy_baseline,
                              speed_mph=speed_mph)
        if simpler[0]:
            _charge_twisty(out)
        if duration_min is not None:
            out = _rank_by_time(out, wind, speed_mph, duration_min)
        if ridden:
            out = _rank_by_recent(out, ridden)
        return out
    ranked = score(cands)
    if _simpler_exists(ranked, target_km, tolerance_km, path_cap, duration_min is not None):
        simpler[0] = True
        ranked = score(cands)
    sw.lap("score")

    # Local-search refinement (Task 6): squeeze more score out of the top few
    # candidates by nudging their corners and re-routing, keeping moves that raise
    # the FULL objective within tolerance. Off by default -> nothing below runs and
    # behaviour is identical. Bounded ORS budget so the free tier is safe.
    if refine:
        note = _refine_candidates(
            cands, ranked, api_key=api_key, ride_type=ride_type, wind=wind,
            target_km=target_km, tolerance_km=tolerance_km, weights=weights,
            busy_baseline=busy_baseline, osm_src=osm_src, corr_cache=corr_cache,
            speed_mph=speed_mph, fast_src=fast_src, service_src=service_src,
            ride_type_for_service=ride_type,
            club_score=(lambda c: club.score_fields(c, club_start, center=club_center))
            if club else None)
        if note:
            notes.append(note)
        if classify and cands:                   # refined geometry can shift the floor
            busy_baseline = min(c.busy_frac for c in cands)
        ranked = score(cands)
        sw.lap("refine")

    def arrive(c):
        """km along `c` -> the local time there."""
        clock = _ride_clock(c, wind, speed_mph)
        return lambda km: when + dt.timedelta(hours=clock(km))

    closest = []
    if workout is not None and workout.efforts:
        note = _check_effort_roads(ranked, wind, workout, speed_mph, fast_src,
                                   read=fast_roads)
        if note:
            missing["stops"] = _stops_read(ranked, wind, workout, speed_mph)
            notes.append(note)
        sw.lap("effort_roads")
        ranked = workout_mod.apply_workout(ranked, wind, workout, speed_mph)
        pool = _on_time(ranked, n_alternatives)
        if path_cap is not None:
            pool = _under_path_cap(pool, path_cap, max_path_pct is not None)
        if cafe_job is not None:
            pool = _with_cafe(pool, cafe_job, cafe_ask, n_alternatives, notes, arrive,
                              efforts=True)
        options = _workout_options(pool, wind, ride_type, target_km, n_alternatives,
                                   notes, duration_min)
        if not any(c.workout_fit.fits for c in ranked):
            closest = workout_mod.closest_fits(ranked, wind, workout, speed_mph)
        sw.lap("workout")
    else:
        pool = _on_time(ranked, n_alternatives)
        if path_cap is not None:
            pool = _under_path_cap(pool, path_cap, max_path_pct is not None)
        if cafe_job is not None:
            pool = _with_cafe(pool, cafe_job, cafe_ask, n_alternatives, notes, arrive)
        options = engine.select_route_options(pool, wind, ride_type, target_km,
                                              n_alternatives=n_alternatives,
                                              duration_min=duration_min)
    if cafe_ask is not None:
        def remake(c, size):
            """A route like `c`, `size` times as long, with the road data the others have."""
            profile = c.profile
            if c.waypoints:
                home = c.waypoints[0]
                pts = [tuple(h + size * (x - h) for h, x in zip(home, p))
                       for p in c.waypoints]
                c = engine.routing._candidate_from_waypoints(
                    api_key, profile or engine.PROFILE_BY_RIDE.get(
                        ride_type, "cycling-regular"), pts, c.shape, 20)
                c.profile = profile
            elif c.shape in engine.SHAPES:
                c = engine.generate_candidates(
                    target_km=min(target_km * size, engine.MAX_RIDE_KM), n=1,
                    shapes=(c.shape,), profile=profile or None, **again)[0]
            else:                                        # a club's own route: one size
                raise ValueError("fixed length")
            if fast_src is not None and fast_src.covers(c.coords):
                _set_traffic(c, fast_src)
            if service_src is not None:
                _set_service(c, service_src, ride_type)
            if corr_cache is not None:
                corr_cache.apply(c)
            if club is not None:
                club.score_fields(c, club_start, center=club_center)
            c.road_checks = surface.RoadChecks(fast=fast_src)
            return c
        ranked = _ride_past_cafes(options, ranked, cafe_ask, cafe_job, api_key, ride_type,
                                  wind, workout, speed_mph, duration_min, arrive, score,
                                  remake)
        _cafe_first(options, path_cap)
        sw.lap("cafe")
    # a route swapped in for its time must keep the path limit too
    spare = (ranked if path_cap is None else _under_path_cap(ranked, path_cap,
                                                             max_path_pct is not None))
    moved = duration_min is not None and _on_time_first(options, spare, wind, speed_mph)
    if path_cap is not None and options:
        _keep_path_limit(options, ranked, path_cap, max_path_pct is not None,
                         n_alternatives, notes)
    if options and (moved or cafe_ask is not None):
        engine.scoring.relabel_options(options, wind, ride_type, target_km, duration_min)
    if duration_min is not None and options:
        if not any(_is_on_time(o.candidate) for o in options):
            notes.append(f"time: no route came within {TIME_TOLERANCE * 100:.0f}% of "
                         f"{duration_min:g} min; these are the closest")
        elif not _is_on_time(options[0].candidate):
            notes.append(f"time: the routes within {TIME_TOLERANCE * 100:.0f}% of "
                         f"{duration_min:g} min don't fit the workout, so the top pick is "
                         f"one that does")
    if any(n.startswith("cafe: couldn't look up") for n in notes):
        missing["cafes"] = lambda: cafes_mod.cafes_near(lat, lng, target_km / 2.0)
    if lost:
        notes.append(f"routes: the routing service was too busy to send {len(lost)} of the "
                     f"routes tried, so a better one may be missing; plan again in a minute")
    naming.name_plan(options, ranked)          # every shown route gets a unique name
    sw.lap("names")
    return PlanResult(location_label=label, when=when, wind=wind, zone=zone,
                      ranked=ranked, options=options, notes=notes, surface_mode=mode,
                      region=region, data_confidence=data_confidence,
                      ors_calls=engine.ors_call_total() - ors_start,
                      timings={**sw.result()}, workout=workout, speed_mph=speed_mph,
                      closest_fits=closest, distance=distance, missing=missing,
                      target_km=target_km, path_cap=path_cap,
                      duration_min=duration_min)


MIN_DURATION_MIN = 20.0
TIME_TOLERANCE = 0.05          # est. time this close to the asked time is "on time"
TIME_COST = 5.0                # route score lost per unit of time error beyond that
TIME_ENOUGH = 3                # this many on-time routes and nothing is re-sized
TIME_RETRIES = 4               # at most this many re-sized candidates (~2 calls each)


def _full_ride_hours(c, wind, speed_mph) -> float:
    """Hours for the whole route at this pace in this wind. (`ride_hours` from the scorer
    leaves out a staged ride's way to and from its loop.)"""
    if not wind.known:
        return engine._polyline_km(c.coords) / (max(1.0, speed_mph) * 1.609344)
    fld = wind.field if wind.field is not None else engine._steady_field(wind)
    return engine._ride_segments(c.coords, fld, max(1.0, speed_mph),
                                 exposure=wind.exposure)[1]


def _ride_clock(c, wind, speed_mph):
    """km along `c` -> hours ridden to get there, at this pace in this wind."""
    segs = []
    if wind.known:
        fld = wind.field if wind.field is not None else engine._steady_field(wind)
        segs = engine._ride_segments(c.coords, fld, max(1.0, speed_mph),
                                     exposure=wind.exposure)[0]
    kms, hours = [0.0], [0.0]
    for d, headwind, _, _ in segs:
        kms.append(kms[-1] + d)
        hours.append(hours[-1] + d / (engine.scoring.ground_speed_mph(
            max(1.0, speed_mph), headwind) * 1.609344))

    def at(km):
        if not segs:
            return km / (max(1.0, speed_mph) * 1.609344)
        k = min(max(bisect.bisect_left(kms, km), 1), len(kms) - 1)
        f = (km - kms[k - 1]) / max(kms[k] - kms[k - 1], 1e-9)
        return hours[k - 1] + max(0.0, min(1.0, f)) * (hours[k] - hours[k - 1])
    return at


def _is_on_time(c) -> bool:
    return c.time_error is None or abs(c.time_error) <= TIME_TOLERANCE


def _on_time_first(options, ranked, wind, speed_mph) -> bool:
    """Never recommend a route that misses the asked time while a suitable one makes it
    (fitting the workout, if the pick does): the best of those moves to the front, taking
    the last slot when it wasn't shown. True when the options changed."""
    if not options or _is_on_time(options[0].candidate):
        return False
    top = options[0]
    need_fit = workout_mod.fits(top.candidate)
    ok = lambda c: _is_on_time(c) and (workout_mod.fits(c) or not need_fit)
    good = [o for o in options[1:] if ok(o.candidate)]
    if good:
        new = next((o for o in good if o.candidate.cafe is not None), good[0])
        options.remove(new)
    else:
        c = next((c for c in ranked if ok(c)), None)
        if c is None:
            return False
        _settle_cafe(c, wind, speed_mph)
        new = engine.RouteOption(c)
        if len(options) > 1:
            options.pop()
    top.lead = "variety"
    options.insert(0, new)
    return True


def _retime_candidates(cands, wind, speed_mph, duration_min, target_km, gen,
                       path_cap=None) -> list:
    """Extra candidates for a plan by time: routes come back longer or shorter than asked
    (roads don't follow the drawn shape) and the wind isn't free, so each shape that
    missed gets one more try, re-sized by how much its first route missed."""
    want = duration_min / 60.0
    ratios = [(c.shape, _full_ride_hours(c, wind, speed_mph) / want) for c in cands]
    if sum(abs(r - 1.0) <= TIME_TOLERANCE and (path_cap is None or c.path_frac <= path_cap)
           for c, (_, r) in zip(cands, ratios)) >= TIME_ENOUGH:
        return []
    first: dict = {}
    low: dict = {}                               # the ones made to stay off paths
    for c, (shape, r) in zip(cands, ratios):
        (low if c.profile else first).setdefault(shape, (r, c.profile))
    off = [(s, r, p) for group in (low, first) for s, (r, p) in group.items()
           if abs(r - 1.0) > TIME_TOLERANCE and s in engine.SHAPES and r > 0]

    def again(shape, ratio, profile):
        km = min(target_km / max(0.5, min(2.0, ratio)), engine.MAX_RIDE_KM)
        extra = {"profile": profile} if profile else {}
        return engine.generate_candidates(target_km=km, n=1, shapes=(shape,), **gen, **extra)
    out = []
    for shape, ratio, profile in off[:TIME_RETRIES]:
        try:
            out += again(shape, ratio, profile)
        except (RuntimeError, ValueError):       # rate limit / no route: keep what we have
            break
    return out


LESS_PATH_TRIES = 3            # extra candidates when the usual ones ride paths too much
PATH_FILL_OVER = 0.15          # alternatives stay within this of the limit when they can
PATH_NEAR = 0.03               # when none is under the limit: the least path and this much more
PATH_MORE_TRAFFIC = 0.05       # leaving the path may cost this much more busy road ...
PATH_OK_TRAFFIC = 0.10         # ... or any amount up to this share of the ride


def _less_path_candidates(cands, cap, n_alternatives, target_km, shapes, gen) -> list:
    """A few more candidates routed to stay off paths, when too few keep under `cap`."""
    low = sum(c.path_frac <= cap for c in cands)
    if low > n_alternatives or low == len(cands):
        return []
    try:
        return engine.generate_candidates(
            target_km=target_km, n=LESS_PATH_TRIES, shapes=[s for s in shapes
                                                            if s != "club loop"] or shapes,
            profile=engine.routing.LESS_PATH_PROFILE, **gen)
    except (RuntimeError, ValueError):           # rate limit: plan with what we have
        return []


def _too_busy(c, than) -> bool:
    """`c` rides clearly more busy road than `than`: no trade for less path."""
    return c.traffic_frac > max(PATH_OK_TRAFFIC, than.traffic_frac + PATH_MORE_TRAFFIC)


def _path_limit(cap, asked) -> float:
    """The most path an alternative may have: the limit itself when the rider set it, a
    little more for the usual one."""
    return cap if asked else cap + PATH_FILL_OVER


TWISTY_PER_MI = 1.5            # more turns than this per mile is a maze ...
TWISTY_COST = 1.0              # ... score lost per turn a mile beyond that
TWISTY_MAX = 0.8


def _turns_per_mi(c) -> float:
    return c.turns / max(c.distance_km / 1.609344, 1.0)


def _simpler_exists(ranked, target_km, tolerance_km, cap, timed) -> bool:
    """A route without many turns that meets the plan's limits (time or distance, paths) and
    isn't clearly busier than the best twisty one."""
    twisty = [c for c in ranked if _turns_per_mi(c) > TWISTY_PER_MI]
    if not twisty:
        return False
    return any(_turns_per_mi(c) <= TWISTY_PER_MI and (cap is None or c.path_frac <= cap)
               and (_is_on_time(c) if timed else
                    abs(c.distance_km - target_km) <= max(tolerance_km, 0.1 * target_km))
               and not _too_busy(c, twisty[0]) for c in ranked)


def _charge_twisty(routes):
    for c in routes:
        c.twisty_cost = min(TWISTY_MAX, TWISTY_COST * max(0.0, _turns_per_mi(c)
                                                          - TWISTY_PER_MI))
        c.total_score -= c.twisty_cost
    routes.sort(key=lambda c: c.total_score, reverse=True)


def _under_path_cap(pool, cap, asked) -> list:
    """The routes to pick options from: those under the path limit. Fewer options are
    better than ones over it, so the rest are left out (without a limit from the rider,
    ones up to PATH_FILL_OVER past it fill up). A route that's clearly busier, off the
    asked time, that loses the workout, or (unless the rider set the limit) with a clearly
    worse wind line can't take the place of a best route that's over the limit: then that
    one stays first, and `_path_note` says why."""
    if not pool or all(c.path_frac <= cap for c in pool):
        return pool
    top, limit = pool[0], _path_limit(cap, asked)

    def as_good(c):
        return (not _too_busy(c, top) and (_is_on_time(c) or not _is_on_time(top))
                and (workout_mod.fits(c) or not workout_mod.fits(top))
                and (asked or top.wind_score - c.wind_score
                     <= engine.scoring.ROADS_MAX_WIND_LOSS))
    if top.path_frac > cap:
        ok = [c for c in pool if c.path_frac <= cap and as_good(c)]
        if not ok:
            low = [c for c in pool if c.path_frac <= limit]
            if not low and asked:                # nothing keeps to it: the least there is
                least = min(c.path_frac for c in pool if as_good(c))
                return [c for c in pool if as_good(c) and c.path_frac <= least + PATH_NEAR]
            return [top] + [c for c in low if c is not top]
    else:
        ok = [c for c in pool if c.path_frac <= cap]
    kept = {id(c) for c in ok}
    return ok + [c for c in pool if id(c) not in kept and c.path_frac <= limit]


def _keep_path_limit(options, ranked, cap, asked, n_alternatives, notes):
    """The last word on the shown options: drop an alternative that's over the path limit
    (a detour or a re-sized route can end up there), and give those still over it their
    `path_why`."""
    limit = _path_limit(cap, asked)
    options[1:] = [o for o in options[1:] if o.candidate.path_frac <= limit]
    top = options[0].candidate
    said = _path_note(top, ranked, cap)
    if said:
        notes.append(said)
        top.path_why = said.removeprefix("paths: ")
    for o in options[1:]:
        if o.candidate.path_frac > cap:
            o.candidate.path_why = (f"{o.candidate.path_frac * 100:.0f}% on paths, over the "
                                    f"usual {cap * 100:.0f}%: kept as an alternative because "
                                    f"too few good routes stay under it")
    if asked and len(options) <= n_alternatives:
        notes.append(f"paths: fewer options than usual, because the other routes found "
                     f"ride more than {cap * 100:.0f}% on paths or are too much like these")


def _path_note(top, ranked, cap) -> str:
    """Why the top pick rides more path than the limit ("" when it doesn't)."""
    if top.path_frac <= cap:
        return ""
    said = f"paths: the top pick is {top.path_frac * 100:.0f}% on paths"
    low = [c for c in ranked if c.path_frac <= cap]
    if not low:
        least = min(c.path_frac for c in ranked)
        return (f"{said}; no route found from here keeps under {cap * 100:.0f}% "
                f"(the least was {least * 100:.0f}%)")
    if all(_too_busy(c, top) for c in low):
        c = min(low, key=lambda c: c.traffic_frac)
        return (f"{said}; kept, because the ways around them use busier roads "
                f"({c.traffic_frac * 100:.0f}% busy against {top.traffic_frac * 100:.0f}%)")
    return (f"{said}; the routes with under {cap * 100:.0f}% did worse on what was asked "
            f"for (wind, time, workout or cafe)")


def _rank_by_time(ranked, wind, speed_mph, duration_min) -> list:
    """Set each route's full ride time and its error, and re-rank with a penalty past
    TIME_TOLERANCE."""
    for c in ranked:
        c.ride_hours = _full_ride_hours(c, wind, speed_mph)
        c.time_error = c.ride_hours * 60.0 / duration_min - 1.0
        c.total_score -= TIME_COST * max(0.0, abs(c.time_error) - TIME_TOLERANCE)
    return sorted(ranked, key=lambda c: c.total_score, reverse=True)


def _rank_by_recent(ranked, ridden) -> list:
    """Set each route's share of recently ridden roads and re-rank with its small cost."""
    for c in ranked:
        c.recent_frac = recent.share(c.coords, ridden)
        c.total_score -= recent.W_RECENT * c.recent_frac
    return sorted(ranked, key=lambda c: c.total_score, reverse=True)


def _on_time(ranked, n_alternatives) -> list:
    """The routes to pick options from: only on-time ones when there are enough of them
    (and, with a workout, one that fits it). A plan by distance: all of them."""
    good = [c for c in ranked if _is_on_time(c)]
    fits = any(workout_mod.fits(c) for c in good) or not any(
        workout_mod.fits(c) for c in ranked)
    return good if len(good) > n_alternatives and fits else ranked


CAFE_WAIT_S = 6.0              # wait at most this much longer for the cafe lookup
# An extra routing call that didn't work out: keep the route there is, never lose the plan
ROUTING_FAILED = (RuntimeError, ValueError, requests.RequestException)
CAFE_CALLS = 8                 # routing calls a plan may spend on its cafe stops
CAFE_TRIES = 2                 # per shown option: cafes to try re-routing to
CAFE_RESIZES = 2               # ... and, on a plan by time, re-sized routes to try


def _with_cafe(pool, job, ask, n_alternatives, notes, arrive, efforts=False) -> list:
    """The routes to pick options from when a cafe stop was asked for: those with one on
    or just off the line, when there are enough; else those first. A route that fits the
    workout is never dropped for one that doesn't."""
    try:
        found = _lookup(job, CAFE_WAIT_S)
    except Exception:                                    # busy servers: plan without it
        notes.append("cafe: couldn't look up cafes just now, so no stop was planned "
                     "(asking again usually works)")
        for c in pool:
            c.cafe_why = "couldn't look up cafes just now"
        return pool
    for c in pool:
        _pick_cafe(c, found, ask, arrive)
    have = [c for c in pool if c.cafe is not None]
    if not have:
        if any(not c.cafe_why.startswith("none is mapped") for c in pool):
            notes.append(f"cafe: no suitable stop on these routes ({pool[0].cafe_why})")
        else:
            notes.append("cafe: none mapped on or near these routes"
                         + (" after the last effort" if ask.after_last_effort and efforts
                            else ""))
        return pool
    if any(workout_mod.fits(c) for c in pool) and not any(workout_mod.fits(c) for c in have):
        notes.append("cafe: the routes that fit the workout pass no cafe")
        return pool
    if len(have) > n_alternatives:
        return have
    return have + [c for c in pool if c.cafe is None]


def _pick_cafe(c, found, ask, arrive):
    got, c.cafe_why = cafes_mod.stops(c, found, ask, arrive(c))
    c.cafe = got[0] if got else None


def _cafe_first(options, path_cap):
    """A stop was asked for: when the pick doesn't go to one, the best option that does
    leads, unless it misses the asked time, the workout or (by a lot) the path limit."""
    top = options[0] if options else None
    if top is None or (top.candidate.cafe is not None and top.candidate.cafe.included):
        return
    ok = [o for o in options[1:] if (c := o.candidate).cafe is not None and c.cafe.included
          and _is_on_time(c) and (workout_mod.fits(c) or not workout_mod.fits(top.candidate))
          and not _too_busy(c, top.candidate)
          and (path_cap is None or c.path_frac <= max(path_cap + PATH_FILL_OVER,
                                                      top.candidate.path_frac))]
    if ok:
        new = max(ok, key=lambda o: o.candidate.total_score)
        options.remove(new)
        options.insert(0, new)
        top.lead = "variety"


def _settle_cafe(c, wind, speed_mph):
    """Fill in a chosen stop's arrival time, and how far off a route left alone it is."""
    if c.cafe is None:
        return
    if not c.cafe.included:
        c.cafe = cafes_mod.unvisited(c.cafe)
    c.cafe = replace(c.cafe, hours_in=_ride_clock(c, wind, speed_mph)(
        c.cafe.km + c.cafe.visit_km / 2.0))


def _ride_past_cafes(options, ranked, ask, job, api_key, ride_type, wind, workout,
                     speed_mph, duration_min, arrive, score, remake) -> list:
    """Re-route each shown option past its cafe when that's off the line, and set the
    riding time to it. On a plan by time a detour that makes the ride too long is made up
    for by a smaller route past a cafe; when that can't be done the route is left alone
    and the stop says how far off it is. Returns `ranked` with the new routes swapped in."""
    if not any(o.candidate.cafe for o in options):
        return ranked
    found = job.result()                                 # there: a stop was picked from it
    left = [CAFE_CALLS]
    efforts = workout is not None and workout.efforts

    def past(c):
        """`c` re-routed past one of its cafes (or `c`, if it rides by one), or None;
        then c.cafe is the best that's left."""
        tried, late = [], None
        for stop in cafes_mod.stops(c, found, ask, arrive(c))[0][:CAFE_TRIES]:
            if stop.on_route:
                c.cafe = stop
                return c
            tried.append(cafes_mod.unvisited(stop))
            if left[0] <= 0:
                break
            left[0] -= 1
            try:
                new, at = cafes_mod.detour(c, stop, ask, api_key, ride_type)
            except ROUTING_FAILED:                       # rate limit / no way through
                break
            if new is None:
                tried[-1] = at
                continue
            new.road_checks = c.road_checks
            score([new])
            if cafes_mod.too_late(at.cafe, arrive(new)(at.km)):
                tried.pop()
                late = at.cafe
                continue
            new.cafe = at
            # everything up to the detour is unchanged, so efforts before it stand;
            # otherwise place them again, and keep the old route if they no longer fit
            if efforts and not (ask.after_last_effort and workout_mod.fits(c)):
                new.workout_fit = workout_mod.fit_workout(new, wind, workout, speed_mph)
                if workout_mod.fits(c) and not new.workout_fit.fits:
                    continue
            return new
        c.cafe = tried[0] if tried else None
        if c.cafe is None and late is not None:
            c.cafe_why = f"{late.name} would be about to close by the time you got there"
        return None

    def resized(c, off):
        """A route like `c`, but `off` times shorter, past a cafe and on time; or None."""
        size = 1.0
        for _ in range(CAFE_RESIZES):
            if left[0] <= 0:
                return None
            left[0] -= 1
            size /= max(0.5, min(2.0, off))
            try:
                new = remake(c, size)
            except ROUTING_FAILED:
                return None
            score([new])
            if efforts:
                new.workout_fit = workout_mod.fit_workout(new, wind, workout, speed_mph)
                if workout_mod.fits(c) and not new.workout_fit.fits:
                    return None
            got = past(new)
            if got is None:
                return None
            if _is_on_time(got):
                return got
            off = 1.0 + got.time_error
        return None

    swapped = {}
    for o in options:
        c = o.candidate
        if c.cafe is None:
            continue
        new = past(c) or c
        if not _is_on_time(new):
            again = resized(c, 1.0 + new.time_error)
            if again is not None:
                new = again
            elif new is not c and abs(c.time_error) < abs(new.time_error):
                c.cafe = replace(c.cafe, visit_km=new.cafe.detour_km, visit_measured=True)
                new = c                                  # closer without it: leave it alone
        if new is not c:
            swapped[id(c)] = o.candidate = new
        _settle_cafe(new, wind, speed_mph)
    return [swapped.get(id(c), c) for c in ranked]


def fit_route(route, start, *, speed_mph=engine.DEFAULT_RIDE_SPEED_MPH, workout=None,
              location_label=None, ride_type="road", fast_roads=True, wind_exposure=True,
              lookup_wait_s=None, surface_known=True) -> PlanResult:
    """Ride an existing route (`existing.py`; a Candidate) through the forecast and fit a
    workout onto it, unchanged. No routing calls.

    Returns the same `PlanResult` a plan does, so front-ends show it the same way:
    option 0 is the route as given and option 1 the same line in reverse (when that makes
    sense), always in that order; `reverse` says whether turning round is better.
    """
    workout = workout_mod.parse_workout(workout)
    when = start if isinstance(start, dt.datetime) else dateparser.parse(start)
    notes, sw = [], _Stopwatch()
    given = route
    lat, lng = given.coords[0]
    km = given.distance_km
    back, why = existing.reverse_of(given)
    routes = [given] + ([back] if back is not None else [])
    pts = given.coords
    box = surface._bbox(pts)
    fast_job = (_background.submit(surface.cached_fast_roads, *box)
                if fast_roads and given.names_known else None)
    hazard_job = (_background.submit(surface.hazards_for, [pts])
                  if fast_roads and workout is not None and workout.efforts else None)
    exposure_job = (_background.submit(exposure.exposure_for, lat, lng, km)
                    if wind_exposure else None)
    wind = engine.get_wind(lat, lng, when, radius_km=km)
    if not wind.known:
        notes.append("wind: couldn't fetch a forecast for this location, so the efforts "
                     "are placed without the wind.")
    sw.lap("wind")
    unknown = set() if surface_known else {"surface"}
    if not given.eles:
        unknown.add("climb")
    fast_src = None
    missing: dict = {}
    if fast_job is not None:
        note, fast_src = _apply_fast_roads(routes, fast_job, wait_s=lookup_wait_s)
        if note:
            notes.append(note)
        if fast_src is None:
            missing["traffic"] = _traffic_read(routes)
    if fast_src is None:
        unknown.add("traffic")
    if not given.names_known:
        notes.append("roads: this file has no cue sheet, so roads can't be named or "
                     "checked for traffic; efforts still avoid its corners.")
    sw.lap("traffic")
    if exposure_job is not None:
        wind = _with_exposure(wind, exposure_job, notes)
        sw.lap("exposure")
    engine.evaluate(routes, wind, ride_type, km, km, speed_mph=speed_mph)
    closest = []
    if workout is not None and workout.efforts:
        note = _check_effort_roads(routes, wind, workout, speed_mph, fast_src,
                                   read=fast_roads,
                                   paved=surface_known and given.unpaved_frac == 0
                                   and given.shape == "route", job=hazard_job,
                                   wait_s=max(0.5, EFFORT_ROADS_WAIT_S
                                              - (time.perf_counter() - sw.t0)))
        if note:
            missing["stops"] = lambda: surface.hazards_for([pts])
            notes.append(note)
        workout_mod.apply_workout(routes, wind, workout, speed_mph)
        if not given.workout_fit.fits:
            notes.append(f"workout: this route doesn't fit every effort "
                         f"({given.workout_fit.note})")
            closest = workout_mod.closest_fits([given], wind, workout, speed_mph)
    given.name = given.name or given.label
    options = [engine.RouteOption(given, "recommended", "As planned",
                                  engine.scoring._option_reasons(given, wind, ride_type),
                                  name=given.name)]
    if back is not None:
        back.name = f"{given.name} (reversed)"
        options.append(engine.RouteOption(
            back, "alternative", "Ridden in reverse",
            engine.scoring._option_reasons(back, wind, ride_type), name=back.name))
    sw.lap("score")
    return PlanResult(location_label=location_label or "the route's start", when=when,
                      wind=wind, zone=None, ranked=routes, options=options, notes=notes,
                      timings={**sw.result()}, workout=workout, speed_mph=speed_mph,
                      closest_fits=closest, unknown=frozenset(unknown), missing=missing,
                      reverse=_compare_reverse(given, back, why, wind, workout))


REVERSE_WIND_MARGIN = 0.15     # on the -2..2 wind score: less than this is a tie
REVERSE_FIT_MARGIN = 0.1       # on the -1..1 effort match


def _compare_reverse(given, back, why, wind, workout) -> dict:
    """{"possible", "workout_better", "wind_better", "summary"} for riding it reversed."""
    if back is None:
        return {"possible": False, "summary": f"Not compared in reverse: {why}."}
    said = []
    fit_better = None
    if workout is not None and workout.efforts:
        a, b = given.workout_fit, back.workout_fit
        rank = {"none": 0, "weak": 1, "strong": 2}
        fit_better = (rank[b.strength] > rank[a.strength]
                      or (b.fits and b.strength == a.strength
                          and b.quality > a.quality + REVERSE_FIT_MARGIN))
        if b.fits and not a.fits:
            said.append("the workout fits only in reverse")
        elif a.fits and not b.fits:
            said.append("the workout doesn't fit in reverse")
        elif not a.fits:
            said.append("the workout doesn't fit either way")
        else:
            said.append("reverse suits the workout better" if fit_better
                        else "reverse is no better for the workout")
    wind_better = None
    if wind.known:
        diff = back.wind_score - given.wind_score
        wind_better = diff > REVERSE_WIND_MARGIN
        said.append("reverse has the better wind (more headwind out, tailwind home)"
                    if wind_better else "as given has the better wind"
                    if diff < -REVERSE_WIND_MARGIN else "the wind is about the same both ways")
    text = "; ".join(said) or "no forecast or workout to compare on"
    return {"possible": True, "workout_better": fit_better, "wind_better": wind_better,
            "summary": text[0].upper() + text[1:] + "."}


EFFORT_ROADS_WAIT_S = 7.0      # a slower read keeps going and is cached for the next plan


def _traffic_read(cands):
    """The speed-limit read for a plan's routes: only the map tiles they pass through, and
    of those only the ones that aren't cached yet."""
    lines = [c.coords for c in cands]
    return lambda: surface.fast_roads_for(lines)


def _stops_read(ranked, wind, workout, speed_mph):
    runs = [r for c in ranked for r in workout_mod.effort_runs(c, wind, workout, speed_mph)]
    return lambda: surface.hazards_for(runs)


def _check_effort_roads(ranked, wind, workout, speed_mph, fast_src, read=True,
                        paved=False, job=None,
                        wait_s=None) -> str:
    """Give each route its `road_checks`: the traffic index the plan already has, plus one
    small OSM read of the stops, lights, rail crossings and rough road where an effort
    could go (`job`: that read, already started). Returns a note when that read didn't make it (then those are unknown)."""
    for c in ranked:
        c.road_checks = surface.RoadChecks(fast=fast_src, paved=paved)
    if not read:
        return ""
    runs = [r for c in ranked
            for r in workout_mod.effort_runs(c, wind, workout, speed_mph)]
    if not runs:
        return ""
    job = job or _background.submit(surface.hazards_for, runs)
    try:
        found = _lookup(job, EFFORT_ROADS_WAIT_S if wait_s is None else wait_s)
    except Exception as exc:                          # slow, or Overpass is down
        job.add_done_callback(lambda f: f.exception())
        log.warning("stops / lights / rail lookup not back: %s: %s", type(exc).__name__,
                    str(exc)[:200])
        return ("roads: couldn't check the efforts for stop signs, lights and rail "
                "crossings in time, so those are marked unknown")
    for c in ranked:
        c.road_checks.hazards = found
    return ""


def _workout_options(ranked, wind, ride_type, target_km, n_alternatives, notes,
                     duration_min=None):
    """Options for a workout plan: picked among the routes that fit every effort; if
    too few fit, the best of the rest fill the slots, flagged as not fitting."""
    fitting = [c for c in ranked if c.workout_fit.fits]
    if not fitting:
        why = ranked[0].workout_fit.note if ranked else ""
        notes.append(f"workout: no route fits every effort ({why}); routes ranked "
                     f"as usual, with efforts placed by time.")
        return engine.select_route_options(ranked, wind, ride_type, target_km,
                                           n_alternatives=n_alternatives,
                                           duration_min=duration_min)
    notes.append(f"workout: {len(fitting)} of {len(ranked)} routes fit every effort")
    options = engine.select_route_options(fitting, wind, ride_type, target_km,
                                          n_alternatives=n_alternatives,
                                          duration_min=duration_min)
    for c in [c for c in ranked if not c.workout_fit.fits]:
        if len(options) >= 1 + n_alternatives:
            break
        options.append(engine.RouteOption(
            c, "alternative", "Doesn't fit the workout",
            [f"workout: {c.workout_fit.note}"]
            + engine.scoring._option_reasons(c, wind, ride_type)))
    return options


# --------------------------------------------------------------------------- #
# Pipeline steps (moved from cli.py; return note strings instead of printing)
# --------------------------------------------------------------------------- #
# A forecast change worth telling the rider about over the ride window.
WIND_CHANGE_MPH = 5.0
WIND_CHANGE_DEG = 45.0
WIND_SHIFT_MIN_MPH = 8.0      # a direction change only matters in a real wind


def _wind_change_note(wind, lat, lng, when, ride_hours):
    """'wind: forecast changes during your ~2 h ride: 14 mph SW -> 4 mph W ...'
    when the start-point wind shifts or drops noticeably over the ride, else ""."""
    d0, s0 = wind.field.at(lat, lng, 0.0)
    d1, s1 = wind.field.at(lat, lng, ride_hours)
    turned = abs((d1 - d0 + 180) % 360 - 180)
    if abs(s1 - s0) < WIND_CHANGE_MPH and (turned < WIND_CHANGE_DEG
                                           or max(s0, s1) < WIND_SHIFT_MIN_MPH):
        return ""
    end = when + dt.timedelta(hours=ride_hours)
    return (f"wind: forecast changes during your ~{ride_hours:.1f} h ride - "
            f"{s0:.0f} mph {engine.compass_label(d0)} at {when:%H:%M} -> "
            f"{s1:.0f} mph {engine.compass_label(d1)} by {end:%H:%M}; routes are "
            f"scored on the wind you'll meet along the way.")


def _resolve_ride_area(ride_area, lat, lng, target_km, archetype=None):
    """Turn the --ride-area value into a staging zone dict + a status note.

    'auto' auto-detects the nearest good quiet riding zone from the start; any
    other value is geocoded and used as a forced zone. Either way the zone is
    rejected if it's so far that the round-trip transit would eat most of the ride
    budget — we want most of the distance spent looping in good country, not
    commuting to it (cap: 2*crow-transit <= 0.6*target). Returns (zone|None, note).
    """
    max_transit_oneway = 0.3 * target_km
    area = ride_area.strip()
    prefer = None if area.lower() == "auto" else engine.parse_compass(area)
    if area.lower() == "auto" or prefer is not None:
        # 'auto' = best zone anywhere; a compass direction = best zone that way.
        zone = zones.find_ride_zone(lat, lng, prefer_bearing=prefer,
                                    archetype=archetype)
        if not zone:
            if prefer is not None:
                return None, (f"ride-area: couldn't find quiet riding to the "
                              f"{engine.compass_label(prefer)} within range — riding "
                              f"from the start.")
            return None, ("ride-area: you're already in good riding country (or "
                          "nothing stands out within range) — riding from the start.")
        bearing = zone["bearing"]
        dist = zone["distance_km"]
    else:
        zlat, zlng, zlabel = engine.geocode(area)
        dist = engine._haversine_km((lat, lng), (zlat, zlng))
        bearing = engine._bearing((lat, lng), (zlat, zlng))
        zone = {"lat": zlat, "lng": zlng, "bearing": bearing,
                "distance_km": dist, "label": zlabel}

    if dist > max_transit_oneway:
        return None, (
            f"ride-area: the {engine.compass_label(bearing)} zone is {dist:.1f} km "
            f"away — too far for a {target_km:.0f} km ride (transit would dominate). "
            f"Riding from the start; try a longer distance to stage there.")

    target_desc = zone.get("label") or f"{engine.compass_label(bearing)} ({bearing:.0f}°)"
    return zone, (f"ride-area: staging toward {target_desc}, ~{dist:.1f} km out; "
                  f"the destination loop is wind-scored.")


def _apply_osm_surface(cands):
    """Override each candidate's paved/unpaved fractions with OSM/Overpass data.

    One Overpass query covers all candidates. On any failure we leave the ORS
    baseline untouched and say so, rather than aborting the whole plan. Returns
    (note, coverage, src) where coverage is the mean share of route length that had
    an OSM surface tag nearby (None if unavailable) — the data-confidence signal —
    and `src` is the built OverpassSurface (or None) so refinement can re-classify
    nudged routes against the SAME index with no extra network calls.
    """
    try:
        src = surface.OverpassSurface().build([c.coords for c in cands])
    except Exception as exc:                              # network / Overpass down
        return f"surface: OSM lookup failed ({exc}); kept ORS surface", None, None
    if not src.way_count and not src.bikelane_count:
        return "surface: no OSM surface tags in this area; kept ORS surface", 0.0, None
    refined = lanes = bad = 0
    cov_sum = cov_n = 0.0
    for c in cands:
        res = src.classify(c.coords)
        if res:
            c.paved_frac, c.unpaved_frac = res
            refined += 1
        lane = src.classify_bikelane(c.coords)
        if lane is not None:
            c.bikelane_frac = lane
            if lane > 0:
                lanes += 1
        qual = src.classify_quality(c.coords)
        if qual is not None:
            c.good_gravel_frac, c.unrideable_frac = qual
            if c.unrideable_frac > 0:
                bad += 1
        cov = src.coverage(c.coords)
        if cov is not None:
            cov_sum += cov
            cov_n += 1
    note = (f"surface: OSM/Overpass ({src.way_count} tagged ways, "
            f"{refined}/{len(cands)} loops refined; "
            f"{src.bikelane_count} bike-lane ways, {lanes} routes use one)")
    if src.quality_count:
        note += (f"; quality graded ({src.quality_count} ways, "
                 f"{bad} routes touch unrideable surface)")
    return note, (cov_sum / cov_n if cov_n else None), src


def _compare_surface(cands):
    """Cross-check ORS vs OSM surface for each route.

    Records both readings on every candidate (surface_by_source['ors'/'osm']),
    flags routes where they disagree by more than SURFACE_DISAGREE, and adopts
    the finer OSM value as the one used for scoring. On Overpass failure the ORS
    baseline is kept untouched.
    """
    for c in cands:
        c.surface_by_source["ors"] = c.unpaved_frac     # current value is ORS baseline
    try:
        src = surface.OverpassSurface().build([c.coords for c in cands])
    except Exception as exc:                             # network / Overpass down
        return f"surface cross-check: OSM lookup failed ({exc}); kept ORS only", None, None
    if not src.way_count and not src.bikelane_count:
        return "surface cross-check: no OSM surface tags in this area; kept ORS only", 0.0, None

    disagree = 0
    cov_sum = cov_n = 0.0
    for c in cands:
        lane = src.classify_bikelane(c.coords)
        if lane is not None:
            c.bikelane_frac = lane
        qual = src.classify_quality(c.coords)
        if qual is not None:
            c.good_gravel_frac, c.unrideable_frac = qual
        cov = src.coverage(c.coords)
        if cov is not None:
            cov_sum += cov
            cov_n += 1
        res = src.classify(c.coords)
        if not res:
            continue
        paved, unpaved = res
        c.surface_by_source["osm"] = unpaved
        c.paved_frac, c.unpaved_frac = paved, unpaved    # OSM is primary for scoring
        if abs(unpaved - c.surface_by_source["ors"]) > SURFACE_DISAGREE:
            disagree += 1
    note = (f"surface cross-check: ORS vs OSM over {src.way_count} tagged ways; "
            f"{disagree}/{len(cands)} routes disagree >{SURFACE_DISAGREE*100:.0f}% "
            f"(scoring uses OSM)")
    return note, (cov_sum / cov_n if cov_n else None), src


# Local-search refinement budget (Task 6): how many top candidates to refine and
# the ORS-call cap per candidate, so the free-tier envelope stays bounded.
REFINE_TOP = 2
REFINE_CALLS_EACH = 5


# Background lookups that must not hold the plan up (the OSM speed-limit read).
# roomy: in an outage each lookup holds its thread until its deadline, and the next plan's
# lookups must not wait behind them
_background = concurrent.futures.ThreadPoolExecutor(max_workers=8)
DOWN_WAIT_S = 1.0            # with every map server failing: time for a cached answer only
REGION_WAIT_S = 15.0


def _lookup(job, wait_s):
    """The result of a background map lookup, waiting at most `wait_s`; about DOWN_WAIT_S
    once every server is failing, even when that turns out mid-wait (on 2026-12-22 plans
    spent 10 of their 15 s on servers that were down). TimeoutError when it isn't back; the
    lookup keeps going and `finish_lookups` retries it."""
    t0 = time.monotonic()
    while True:
        waited = time.monotonic() - t0
        down = surface.servers_down()
        left = (min(wait_s, DOWN_WAIT_S) if down else wait_s) - waited
        done, _ = concurrent.futures.wait([job], timeout=max(0.0, min(left, 0.25)))
        if done:
            return job.result()
        if left <= 0:
            raise concurrent.futures.TimeoutError(
                f"waited {waited:.1f} s" + (", every map server is failing" if down else ""))


FAST_REACH_FRAC = 0.4        # loops/lollipops/rectangles stay within ~0.35 x distance
FAST_WAIT_S = 8.0            # once routes are ready, wait at most this for the lookup;
                             # a slower one keeps going and is cached for the next plan


log = logging.getLogger("windroute.lookups")
TRAFFIC_LATE = ("traffic: speed limits are still loading, so this plan is ranked on road "
                "type only")
SERVICE_LATE = ("roads: the parking-lot / service-road check was still loading, so this "
                "plan doesn't avoid them")
LATE_WAITS_S = (0, 30, 60, 120, 240)     # pauses before each try at a lookup that's late
PRELOAD_WAITS_S = (20, 120, 600, 1800)
_late_slots = threading.BoundedSemaphore(2)     # free, shared servers: few at a time
# What a plan's notes say once the lookup is in (it's cached then, so this holds).
LATE_NOTES = {
    "traffic": ("traffic:", "traffic: speed limits came in after these routes were ranked. "
                "The busy-road figures now include them; plan again to rank with them"),
    "stops": ("roads: couldn't check the efforts", "roads: stop signs, lights and rail "
              "crossings came in after the efforts were placed. Each effort's road_quality "
              "now includes them; plan again to place the efforts around them"),
    "service": (("roads: the parking-lot", "roads: couldn't check for parking"), "roads: the parking-lot / service-road check came in after these "
                "routes were ranked; plan again to use it"),
    "cafes": ("cafe: couldn't look up", "cafe: the cafes near here came in after this plan; "
              "plan again to stop at one"),
}
STATE_NOTES = {
    "traffic": {"loading": TRAFFIC_LATE,
                "failed": "traffic: speed limits couldn't be loaded (OpenStreetMap didn't "
                          "answer, after several tries), so this plan is ranked on road type "
                          "only"},
    "service": {"loading": SERVICE_LATE,
                "failed": "roads: the parking-lot / service-road check couldn't be loaded "
                          "(OpenStreetMap didn't answer, after several tries), so this plan "
                          "doesn't avoid them"},
}


def _keep_trying(jobs: dict, waits, done=None) -> threading.Thread:
    """Call each of `jobs` (name -> a read that fills a cache) until it works, pausing
    `waits` between rounds, on a background thread. After each round that changed
    something: `done({name: data}, failed names)`; failed ones only after the last round."""
    left = dict(jobs)

    def run():
        for k, wait in enumerate(waits):
            time.sleep(wait)
            got = {}
            for name in list(left):
                t0 = time.monotonic()
                try:
                    with _late_slots:
                        got[name] = left[name]()
                except Exception as exc:
                    log.warning("lookup %s failed after %.1f s (try %d of %d): %s: %s", name,
                                time.monotonic() - t0, k + 1, len(waits),
                                type(exc).__name__, str(exc)[:200])
                else:
                    left.pop(name)
                    log.info("lookup %s loaded in %.1f s (try %d)", name,
                             time.monotonic() - t0, k + 1)
            last = not left or k == len(waits) - 1
            if done is not None and (got or last):
                try:
                    done(got, set(left) if last else set())
                except Exception:
                    log.exception("couldn't use a late lookup")
            if last:
                return
    t = threading.Thread(target=run, daemon=True, name="late-lookups")
    t.start()
    return t


def say_lookups(notes, states: dict) -> list:
    """A plan's notes with those about late lookups matching their state (`states`: name ->
    "loading" / "failed"), so the notes and the plan's `road_checks` say the same."""
    out = list(notes)
    for name, state in states.items():
        said = STATE_NOTES.get(name, {}).get(state)
        if said:
            start, came = LATE_NOTES[name]
            out = [said if n.startswith(start) and n != came else n for n in out]
    return out


def finish_lookups(result, done=None):
    """Keep reading what a plan didn't get in time, so it's cached for the next plan here.
    `done` (see `_keep_trying`) can put it in this one with `apply_late`."""
    if result.missing:
        _keep_trying(result.missing, LATE_WAITS_S, done)


def apply_late(result, got: dict, ride_type="road"):
    """Fill in a finished plan's road checks from lookups that came in late. The routes,
    their order and the effort placements stay as they were."""
    cands = {id(c): c for c in [*result.ranked, *(o.candidate for o in result.options)]}
    for c in cands.values():
        if c.road_checks is None:
            c.road_checks = surface.RoadChecks()
        src = got.get("traffic")
        if src is not None and src.covers(c.coords):
            _set_traffic(c, src)
            c.road_checks.fast = src
        if "stops" in got:
            c.road_checks.hazards = got["stops"]
        if "service" in got:
            _set_service(c, got["service"], ride_type)
    if "traffic" in got:
        result.unknown = result.unknown - {"traffic"}
    for o in result.options:
        if result.workout is not None:
            workout_mod.rate_roads(o.candidate, result.wind, result.speed_mph)
        if result.target_km is None:
            o.reasons = engine.scoring._option_reasons(o.candidate, result.wind, ride_type)
    if result.target_km is not None and result.options:
        engine.scoring.relabel_options(result.options, result.wind, ride_type,
                                       result.target_km, result.duration_min)
    for name in got:
        start, after = LATE_NOTES[name]
        result.notes[:] = [after if n.startswith(start) else n for n in result.notes]
        result.missing.pop(name, None)


def preload_areas(points, target_km=60.0):
    """Read the roads around these starts in the background, so the first plan from one
    has them. A stored read is reused; starts close together share one."""
    groups: list = []
    for p in points:
        g = next((g for g in groups if engine._haversine_km(g[0], p) <= PRELOAD_SHARE_KM), None)
        groups.append([p]) if g is None else g.append(p)

    def read(g):
        reach = target_km * FAST_REACH_FRAC + 1.0 + max(engine._haversine_km(g[0], p) for p in g)
        return lambda: surface.fast_roads_near(*g[0], reach)
    if groups:                                   # numbered: a home address stays off the log
        return _keep_trying({f"roads near saved starts {k + 1}": read(g)
                             for k, g in enumerate(groups)}, PRELOAD_WAITS_S)


PRELOAD_SHARE_KM = 10.0


def _start_fast_roads(lat, lng, target_km):
    return _background.submit(surface.fast_roads_near, lat, lng,
                              target_km * FAST_REACH_FRAC + 1.0)


EXPOSURE_WAIT_S = 3.0        # by scoring time the ~1 s fetch is almost always done


def _with_exposure(wind, job, notes):
    """`wind` carrying the land-cover exposure map, for this plan only (the forecast
    object is shared through a cache, so it's copied, never changed). Unchanged when
    the map isn't ready in time or the land-cover service failed: wind is then
    scored bearing-only, as before."""
    try:
        emap = job.result(timeout=EXPOSURE_WAIT_S)
    except Exception:                          # timed out or failed
        emap = None
    if emap is None:
        notes.append("wind exposure: land cover unavailable; wind scored as if the "
                     "whole ride were in the open")
        return wind
    return replace(wind, exposure=emap)


def prefetch_area(lat, lng, target_km, exact=False):
    """Start the road lookup for a ride from (lat, lng) before Plan is pressed.

    The plan form calls this (via /prefetch) when the start or distance changes, so
    the slow OSM read is usually cached - or already running, which a plan then
    joins - by the time the rider plans. With `exact` (a picked start, which the
    plan will use as-is) the wind forecast for that start is fetched too; a map-area
    point wouldn't match the plan's start, so it skips that. Fire and forget:
    failures are ignored."""
    job = _start_fast_roads(lat, lng, target_km)
    job.add_done_callback(lambda f: f.exception())       # read it so it isn't logged
    if exact:
        wjob = _background.submit(engine.prefetch_forecast, lat, lng, target_km)
        wjob.add_done_callback(lambda f: f.exception())
        ejob = _background.submit(exposure.exposure_for, lat, lng, target_km)
        ejob.add_done_callback(lambda f: f.exception())
    return job


def _apply_fast_roads(cands, job=None, wait_s=None):
    """Charge each candidate's traffic from the OSM lookup. Returns (note, src).

    `job` is the lookup started early (`_start_fast_roads`); a route that leaves its
    area (a staged ride) gets one more lookup covering every route. The lookup finds
    fast roads (speed limit / lanes) and numbered state / US routes; `_set_traffic`
    then charges every stretch to exactly one bucket. On failure the candidates keep
    ORS's busy / poor shares and the note says the check was skipped.
    """
    lines = [c.coords for c in cands]
    try:
        src = _lookup(job, wait_s or FAST_WAIT_S) if job is not None else None
        if src is None or not all(src.covers(line) for line in lines):
            src = surface.fast_roads_for(lines, deadline_s=DOWN_WAIT_S if surface.servers_down()
                                         else 15 if job is not None else 30)
    except Exception as exc:                              # slow, or Overpass is down
        try:                            # the area isn't all in, but the routes' part may be
            src = surface.fast_roads_for(lines, deadline_s=0)
        except RuntimeError:
            if isinstance(exc, concurrent.futures.TimeoutError):
                log.warning("traffic lookup: not back in time (%s)", exc)
                return TRAFFIC_LATE, None
            log.warning("traffic lookup failed: %s: %s", type(exc).__name__, str(exc)[:200])
            return ("traffic: couldn't check speed limits right now (OpenStreetMap "
                    "lookup failed); ranked on road type only"), None
    for c in cands:
        _set_traffic(c, src)
    return "", src


SERVICE_WAIT_S = 10.0        # from when routes are ready (overlaps the traffic wait);
                             # a slower read keeps going and is cached for the next plan
SERVICE_FREE_ENDS_KM = 0.3   # leaving / reaching the start's parking lot is free


def _apply_service_roads(cands, job, ride_type, wait_s=SERVICE_WAIT_S):
    """Set each candidate's service_frac from the background ServiceRoads read.
    Returns (note, src); on a slow or failed read the routes keep 0 and say so."""
    try:
        src = _lookup(job, wait_s)
    except concurrent.futures.TimeoutError as exc:
        job.add_done_callback(lambda f: f.exception())   # finishes into the cache
        log.warning("service-road lookup: not back in time (%s)", exc)
        return SERVICE_LATE, None
    except Exception as exc:
        log.warning("service-road lookup failed: %s: %s", type(exc).__name__,
                    str(exc)[:200])
        return ("roads: couldn't check for parking lots / service roads right now "
                "(OpenStreetMap lookup failed)"), None
    for c in cands:
        _set_service(c, src, ride_type)
    return "", src


def _set_service(c, src, ride_type):
    """service_frac = share of `c` on OSM service ways (and tracks, on road rides)
    along its unnamed stretches, leaving the first/last SERVICE_FREE_ENDS_KM free."""
    names = c.road_names or []
    if len(names) != len(c.coords) or len(c.coords) < 2:
        return
    count = ("service",) if ride_type == "gravel" else ("service", "track")
    seg = [engine._haversine_km(a, b) for a, b in zip(c.coords, c.coords[1:])]
    total = sum(seg)
    if total <= 0:
        return
    run = svc = 0.0
    for i, d in enumerate(seg):
        start, run = run, run + d
        if start < SERVICE_FREE_ENDS_KM or run > total - SERVICE_FREE_ENDS_KM:
            continue
        n = names[i]
        if str(n).strip() or getattr(n, "waytype", None) in engine.PATH_WAYTYPES:
            continue
        a, b = c.coords[i], c.coords[i + 1]
        if src.kind(((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)) in count:
            svc += d
    c.service_frac = svc / total


_TIER_FIELD = {"national": "national_route_frac", "state": "state_route_frac",
               "town-state": "town_state_route_frac"}


def _set_traffic(c, src):
    """Charge each stretch of `c` to ONE traffic bucket, strongest claim first:
    numbered route (OSM ref) > ORS busy State Road > ORS poor-for-bikes > OSM fast.

    Bike markings: a painted lane on a busy road (main class, or one ORS rates poor)
    earns the lane bonus and isn't charged as poor - ORS rates by road class and
    gives Bradley Ave's lane stretch the same 5/10 as IL 47. A lane on a quiet road
    earns nothing (it's fine without). Sharrows earn their bonus on any road.

    The ORS class of each stretch rides on its road name (`routing.RoadName`). A
    candidate without it (built elsewhere) keeps ORS's busy / poor shares, and only
    what's left over is counted as numbered route / fast.
    """
    coords, names = c.coords, c.road_names
    if len(coords) < 2:
        return
    names = names if names and len(names) == len(coords) else [""] * len(coords)
    classed = all(hasattr(n, "suit") for n in names)
    km = {"busy": 0.0, "poor": 0.0, "fast": 0.0, "lane": 0.0, "sharrow": 0.0,
          **{t: 0.0 for t in _TIER_FIELD}}
    total = 0.0
    for i, (a, b) in enumerate(zip(coords, coords[1:])):
        d = engine._haversine_km(a, b)
        total += d
        road = src.kind(((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0), names[i])
        poor = (classed and names[i].suit is not None
                and names[i].suit <= engine.SUIT_POOR_MAX)
        busy_lane = road.lane and (road.main or poor)
        if busy_lane:
            km["lane"] += d
        elif road.sharrow:
            km["sharrow"] += d
        if road.tier:
            km[road.tier] += d
        elif not classed:
            km["fast"] += d if road.fast else 0.0
        elif names[i].waytype in engine.BUSY_WAYTYPES:
            km["busy"] += d
        elif poor and not busy_lane:
            km["poor"] += d
        elif road.fast:
            km["fast"] += d
    if total <= 0:
        return
    for tier, attr in _TIER_FIELD.items():
        setattr(c, attr, km[tier] / total)
    c.busy_lane_frac, c.sharrow_frac = km["lane"] / total, km["sharrow"] / total
    if classed:
        c.busy_frac, c.poor_road_frac = km["busy"] / total, km["poor"] / total
        c.fast_road_frac = km["fast"] / total
    else:
        routes = sum(km[t] for t in _TIER_FIELD) / total
        c.fast_road_frac = max(0.0, km["fast"] / total - c.busy_frac - c.poor_road_frac)
        c.poor_road_frac = max(0.0, c.poor_road_frac - routes)


def _refine_candidates(cands, ranked, *, api_key, ride_type, wind, target_km,
                       tolerance_km, weights, busy_baseline, osm_src, corr_cache,
                       speed_mph=engine.DEFAULT_RIDE_SPEED_MPH, fast_src=None,
                       club_score=None, service_src=None, ride_type_for_service="road"):
    """Local-search refine the top few candidates in place (work-plan Task 6).

    Builds a full-objective `score_fn` — the SAME OSM overlays + corrections + scoring
    the seeds got, reusing the prebuilt OverpassSurface index (no extra network) — and
    hill-climbs each top candidate's corners via `engine.refine_candidate`, replacing
    any improved seed in `cands`. The seed's own score is the baseline (never re-scored,
    so its one-time corrections aren't double-applied). Returns a status note (or "").
    """
    profile = engine.PROFILE_BY_RIDE.get(ride_type, "cycling-regular")

    def score_fn(c):
        if osm_src is not None:                 # re-apply OSM tags (reuses the index)
            res = osm_src.classify(c.coords)
            if res:
                c.paved_frac, c.unpaved_frac = res
            lane = osm_src.classify_bikelane(c.coords)
            if lane is not None:
                c.bikelane_frac = lane
            qual = osm_src.classify_quality(c.coords)
            if qual is not None:
                c.good_gravel_frac, c.unrideable_frac = qual
        if fast_src is not None:
            _set_traffic(c, fast_src)
        if service_src is not None:           # a nudge onto a stretch the read didn't
            _set_service(c, service_src, ride_type_for_service)   # cover counts as 0
        if corr_cache is not None:
            corr_cache.apply(c)
        if club_score is not None:
            club_score(c)
        engine.evaluate([c], wind, ride_type, target_km, tolerance_km,
                        weights=weights, busy_baseline=busy_baseline,
                        speed_mph=speed_mph)
        return c.total_score

    refinable = [c for c in ranked if c.waypoints][:REFINE_TOP]
    if not refinable:
        return ""
    improved = used = 0
    # Each seed's hill-climb is a serial chain of ORS calls on its own copies (the
    # seed itself isn't touched), so the seeds climb side by side; results are read
    # back in rank order, so the outcome matches the one-at-a-time version.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(refinable)) as ex:
        jobs = [ex.submit(engine.refine_candidate, seed, api_key, profile, target_km,
                          tolerance_km, score_fn, max_calls=REFINE_CALLS_EACH)
                for seed in refinable]
        results = [j.result() for j in jobs]
    for seed, (best, calls) in zip(refinable, results):
        used += calls
        if best is not seed:
            cands[cands.index(seed)] = best
            improved += 1
    if not used:
        return ""
    return (f"refine: nudged {len(refinable)} top route(s), {improved} improved "
            f"({used} extra ORS calls)")


def _surface_confidence(mode, coverage):
    """Map the surface mode + OSM coverage to (confidence_label, note_or_None).

    Honest degradation (work-plan Task 5): rather than presenting a confidently-
    wrong gravel estimate where data is thin, flag it. `ors`-mode plans are labelled
    'ors-baseline' (coarse ORS buckets, the known default limitation — no nag). In
    `osm`/`both`, sparse OSM surface tagging (coverage below the threshold, or none
    at all) is flagged 'low' with a user-facing note.
    """
    if mode not in ("osm", "both"):
        return "ors-baseline", None
    if coverage is None:                          # OSM lookup failed entirely
        return "low", ("data confidence LOW: couldn't read OSM surface data here — "
                       "gravel estimates fall back to coarse ORS buckets.")
    if coverage < LOW_COVERAGE_FRAC:
        return "low", (f"data confidence LOW: only ~{coverage * 100:.0f}% of the route "
                       f"has OSM surface tags — treat the gravel figures as a rough hint "
                       f"(Street View still wins for surface truth).")
    return "ok", None


def _apply_corrections(cands, corrections_file):
    """Overlay the personal correction cache on every candidate.

    Returns (note, cache): note is "" (not nagging) when the cache is empty or no
    route touches a marked road; `cache` is the built CorrectionCache (or None) so
    refinement can apply the same notes to nudged routes.
    """
    cache = CorrectionCache.load(corrections_file)
    if not cache.records:
        return "", None
    cache.build()
    touched = 0
    surf_km = traf_km = 0.0
    for c in cands:
        s, t = cache.apply(c)
        if s or t:
            touched += 1
        surf_km += s
        traf_km += t
    if not touched:
        return (f"corrections: {len(cache.records)} on file, "
                f"none on these routes"), cache
    return (f"corrections: applied {len(cache.records)} personal note(s) - "
            f"{touched}/{len(cands)} routes adjusted "
            f"({surf_km:.1f} km surface, {traf_km:.1f} km traffic)"), cache

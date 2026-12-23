# BikeRouteGen — context handoff

**Point a new chat here:** "Read `PROJECT_CONTEXT.md` for context before we start."
This file is the single source of truth for what the project is, what's built, and
the non-obvious decisions behind it. Keep it updated when you finish a feature.

**How it's used now (Dec 2026):** the owner uses the **hosted Render site**
(bikeroutegen.onrender.com, deployed from `main`), the **Claude connector** (claude.ai as a
coach: "plan Saturday's ride"), and **club mode** for the Champaign-Urbana club on the same
service (routes.illinicycling.org), plus the club's Discord `/route` command. The CLI is for development, road notes, trip import and
`club-build`.

**Current work:** `GAME_PLAN.md` — the agreed next steps (traffic counts, routability,
OAuth for the connector, ...) with API facts, ground rules, the owner's open questions and
a status log of what shipped. Start there when picking up new work. The
"work-plan Task N" / "CODE_HEALTH Task X" references below point at the finished plans
in `docs/archive/` (`ROUTE_ALGO_WORKPLAN.md`, `CODE_HEALTH_WORKPLAN.md`).

---

## What it is

`BikeRouteGen` is a **wind-smart cycling route generator** (Python package
`windroute/`). Give it a start point, distance, ride time, and ride type; it pulls
the wind forecast for that hour, generates candidate routes, scores them so you
ride **into the wind while fresh and get the tailwind home** — using the wind you'll
*meet* as the forecast changes through the ride, at your pace — and returns a
**recommended route plus two alternatives** (each leading on a different benefit): as
labelled maps + GPX files from the CLI (`route.png/.gpx`, `route-alt1.*`, `route-alt2.*`)
or on an interactive map in the web app, for import into Ride with GPS.

- **Location:** the project folder (`path\to\BikeRouteGen`)
- **APIs:** OpenRouteService (routing, needs free key), **Esri** World Geocoding (address
  search, first choice) and the **US Census** geocoder (backup), Esri-hosted land cover (wind
  shelter, open country), Open-Meteo (geocode + wind / conditions
  forecast + **archive** for historical wind, no key) with **US NWS** (`api.weather.gov`)
  as a wind fallback, OSM Nominatim (address geocode), **Photon** (komoot; web-form
  location autocomplete — built for type-ahead, which Nominatim's policy forbids),
  Overpass (OSM surface / bike-lane / speed-limit / service-road / stop-sign / cafe / farmland
  reads), **Ride with GPS v1** (trip import, route upload; needs an api_key + auth_token),
  Discord interactions, and optional **Upstash Redis** (`store.py`). Route names use a
  bundled GeoNames list, no lookups. `ORS_API_KEY` is saved at the
  Windows **User** level; RWGPS creds live in `~/.windroute/rwgps.json`.
- **Owner's riding preferences (these drive the scoring):** quiet county/township
  roads; avoid busy US-highways; dislikes pure out-and-backs (retracing); uses multiuse
  paths as **connectors to reach good riding, never as the ride itself** (would never
  out-and-back a trail); loves on-road bike lanes; rides *out toward quiet rural roads
  and open farmland* for quiet riding. (All confirmed by trip-history analysis — see findings.)
  - **Wind beats roads (owner, 2026-12-22: "I'd rather have better wind than better roads").**
    This replaces the June reading that road quality outranks the wind line. Open country and
    quiet roads only settle close calls; see "Open country". Good roads still beat proximity: the
    home area (Mokena, IL) is suburban but rural country surrounds it; the owner happily rides a
    **crosswind transit** to get off suburban roads onto quiet farm roads. Default plans aim some
    candidates at open country since 2026-12-21; `--ride-area auto` still stages there on request.
  - **Sequences wind by EXPOSURE, not just bearing:** routes headwind legs through sheltered
    paths/urban and saves open rural/farmland for the tailwind leg. Scored since 2026-12-17
    ("Wind exposure"). Validated by recovery.gpx (Mokena, WSW wind, 2026-06-15).

## How to run (PowerShell)

```powershell
cd path\to\BikeRouteGen
.\.venv\Scripts\Activate.ps1
python -m windroute.cli plan -l "Chicago, IL" -d 30 -s "2026-06-14 08:00" -r road
python -m windroute.cli plan -l "Mokena, IL" -d 30 --speed 18   # still-air pace (default 17)
python -m windroute.cli plan -l "Aspen, CO" -d 25 --classify   # adapt tuning to terrain
python -m windroute.cli classify -l "Aspen, CO"                # terrain archetype only (no ORS key)
```

`--classify` (and the `classify` command) read the terrain archetype (Tasks 1-2) and adapt
weights/shapes/zones + normalize the busy penalty (Task 4a); off by default so the validated
grid-farmland road path stays byte-identical. `classify` needs no ORS key (Overpass + Open-Meteo only).

`ORS_API_KEY` is set at User level, so new terminals inherit it. If a terminal was
open *before* it was set, load it manually:
```powershell
$env:ORS_API_KEY = [Environment]::GetEnvironmentVariable("ORS_API_KEY","User")
```

**Learn from your Ride with GPS history** (no password needed — paste an api_key +
auth_token from the API client's edit page at ridewithgps.com/settings/developers):
```powershell
python -m windroute.cli rwgps-login --api-key <KEY> --auth-token <TOKEN>
python -m windroute.cli import --limit 200      # newest 200 trips -> ~/.windroute/trips
python -m windroute.cli learn                   # full report (slow: OSM + wind per trip)
python -m windroute.cli learn --no-surface      # fast: geometry/distance/direction only
```
Full setup + every option is in `README.md`.

**Local web app (no terminal):** `python webapp.py` (or double-click `run.bat`) starts
a Flask server on `127.0.0.1:5000` and opens a browser. It's a map-first app: a side
panel (phone: bottom sheet) next to a full-height Leaflet map. The form runs
`plan_routes`; the results put **every ranked candidate** on the map with a card + GPX
download, the selected route with direction chevrons, wind arrows per section and an
elevation profile, plus Share / Edit plan. GPX files are written to `static/out/`
(gitignored, swept after 1 h). `webapp.py` reads `HOST`/`PORT` from the env (default
local), so the same file serves locally and on a server. Form: start point by address
search (browser asks Esri first, then Photon / `/suggest`; see "Address search"), map
click, or "my location"; pace (default 17); **When** is a `datetime-local` picker
defaulting to the next quarter hour, with quick picks and a sunrise/sunset read-back
(see "When field"); each advanced option has an **ⓘ hover tooltip**; a fresh form opens
on this browser's last start (no pre-filled town otherwise).
Routes: `/` form, `/plan`, `/share` (shared-link page), `/s/<id>` (short link), `/suggest`,
`/prefetch`, `/rwgps/send`, `/about`, `/healthz`, `/download/<file>`. `run.bat` is **self-healing**: it builds the venv on first run and
rebuilds it if one was synced from another machine (a venv isn't relocatable — see gotchas).

**Previewing locally from Claude Code:** the `bikeroutegen` entry in
`Code\claude\.claude\launch.json` serves the app with waitress on port 5062 (no browser
pop-up). The project moved to `Code\Personal\BikeRouteGen`; the older `webapp`,
`webapp-c` and `webapp-club` entries still point at old paths.

**Hosting / future self-host (so friends need no key):** since Dec 2026 the start
command is `uvicorn asgi:app --host 0.0.0.0 --port $PORT --proxy-headers
--forwarded-allow-ips="*" --no-access-log --workers 1` (`Procfile`; Render's dashboard
start command must match): `asgi.py` = the Flask site through a2wsgi + the Claude
connector (see "Claude connector"). `waitress-serve --listen=*:$PORT webapp:app` still
serves the site alone. Uptime pinger can hit `/healthz`. CURRENT: hosted on Render (free tier), deployed from `main` — the owner verifies UI fixes there. To set up: connect the repo, that
start command, and set `ORS_API_KEY` as a server SECRET (never in the public repo).
FUTURE self-host (owner wants their own mini server eventually, doesn't have one yet,
2026-06): the SAME `waitress-serve` command runs on any box (Windows/Linux/Pi) — set
`ORS_API_KEY` in that machine's env, open the port, done. No code changes; the env-
driven HOST/PORT + waitress are the provisions for it. Watch the ORS free-tier limit
(~2000 calls/day, ~12-15 per plan) — a paid key or self-hosted ORS if it grows.

**Public-instance hardening (all default-on, no config):** security headers (CSP
`default-src 'self'`, X-Frame-Options, Referrer-Policy, HSTS over HTTPS), server-side
input clamps (candidates 1-20, distance/tolerance bounds; rides capped at
`routing.MAX_RIDE_KM` = 250 km, checked before any lookup), a per-IP in-memory rate limit
on `/plan` (30 / 5 min, env `RATE_LIMIT_PLANS` — each plan is ~12-15 ORS calls) plus a
**site-wide cap of 1,800 ORS calls per rolling 24 h** (env `SITE_ORS_PER_DAY`). The
site-wide cap covers many addresses at once. The per-IP key (`webapp._client_ip`) is
`CF-Connecting-IP` when `RENDER` is set: Cloudflare sits in front of Render, sets it itself
and answers 403 to a request that brings its own. Never key on `X-Forwarded-For` (its first
entry is whatever the client sent; confirmed on the live site 2026-12-22) or, on Render, on
`remote_addr` (uvicorn fills it from that header). IPv6 is limited per /64. Both limits are
per process and reset on restart. `/suggest` allows 300 per 5 min. Places and start times
over 200 characters are refused before parsing (`geocode.check_length`): the lat/lng regex
takes seconds on 20,000 characters and holds up the whole process. Also a 32 KB body cap, friendly error
messages (raw exceptions logged not shown), and a visible **`/about`** page (privacy
policy + ride-safety / "vibecoded, no warranty" disclaimer) linked from a heads-up banner
and footer.

## Architecture / file map

```
windroute/
  engine.py       COMPATIBILITY FACADE: re-exports the modules below as the historical flat
                  `engine.NAME` namespace (call sites unchanged). To MONKEYPATCH an internal,
                  patch its HOME module, not engine (CODE_HEALTH Task C1).
  models.py       data containers: Wind / WindField (hourly wind over the ride area, IDW +
                  linear-time lookup) / Candidate / RouteOption
  geometry.py     pure primitives: _bearing/_haversine_km/_destination/_polyline_km/
                  _self_intersections/_thin + compass_label/parse_compass/COMPASS_16
  geocode.py      geocode (coords / addresses via Esri -> biased Photon -> Census ->
                  Nominatim / towns) + suggest_places (Esri first, then Photon + Census,
                  map-area bias, 15-min cache) + house_number/missing_house_number +
                  DMS/coords parsing
  exposure.py     land-cover shelter map (Impact Observatory/Esri 10 m) -> wind factor
  wind.py         get_wind (+ get_wind_historical): Open-Meteo primary (one multi-location
                  request -> WindField), US NWS fallback (start-point field), calm
                  Wind(known=False) on dual failure (Task B1)
  routing.py      ORS directions, geometric shapes, generate_candidates (CONCURRENT, Task A2),
                  refine_candidate, surface/waytype fractions, _smoothed_ascent
  scoring.py      RouteWeights + archetype tables, wind_score (classic) + timed_wind_score /
                  ground_speed_mph / best_aim_bearing (changing wind), evaluate,
                  for_light_wind, select_route_options, wind_summary / wind_verdict
  planner.py      SHARED pipeline: plan_routes() -> PlanResult (geocode->wind->staging->generate->surface->corrections->evaluate->options); optional location_label override. No printing/files. CLI + web both call it.
  zones.py        find_ride_zone: best quiet riding zone, nearest OR a forced compass direction (prefer_bearing) — for --ride-area staging
  regions.py      classify_region -> RegionProfile (terrain archetype): one Overpass read (roads + land-use) + Open-Meteo elevation (relief), cached per ~0.1° cell. classify_archetype() is pure. Drives weights / shapes / zones only with `--classify` (Task 2)
  surface.py      OSM/Overpass surface + bike-lane + busy/path + gravel-quality source (OverpassSurface); speed limits (tiles), service roads, stop signs / hazards; `servers_down`; overpass_json mirror-fallback; SurfaceProvider registry (Task 5)
  corrections.py  personal correction cache (~/.windroute/corrections.json) + road-notes parser
  rwgps.py        Ride with GPS v1 API client (auth, list/fetch trips, trip cache, creds, route upload)
  workout.py      workout-aware planning: effort windows (DP over efforts), fit ranking,
                  Intervals.icu distance-step text, effort course points (pure)
  learn.py        analyse imported trips -> rider profile + suggested weight changes (pure); geographic clustering + region_mismatch_note + save/load training-region archetype (Task 8)
  club.py         club mode: config, club roads grid, exits, route library
  existing.py     a route from Ride with GPS / GPX / TCX as a Candidate; reversing one
  conditions.py   temperature, rain, ice, daylight; best start times (Open-Meteo)
  store.py        optional Upstash Redis store (survives a deploy); off without its env vars
  recent.py       share of a route on recently sent routes (`avoid_recent`)
  cafes.py        optional cafe stop: lookup, best pass, one-call detour
  hours.py        OSM opening_hours: open at a given time, or unknown
  naming.py       route names, offline, from data/places.tsv.gz (GeoNames)
  cues.py         turn-by-turn cues + TCX course file (cues + effort course points)
  render.py       map image + GPX output
  cli.py          CLI front-end: plan / classify / mark / roads-import / corrections / forget / rwgps-login / import / learn / club-build
webapp.py         local/hosted web front-end (Flask): / /plan /share /suggest /about /download;
                  builds the results page payload (#route-data JSON); headers + rate limit
mcp_server.py     Claude connector (MCP tools) over planner + webapp.build_results
asgi.py           prod ASGI app: MCP at /mcp/<MCP_SECRET> + Flask via a2wsgi (uvicorn)
discord_bot.py    club /route slash command: /discord/interactions (signed by Discord), plans in
                  club mode, edits the deferred reply via the interaction webhook
scripts/register_discord_commands.py  registers /route (run locally with the bot token)
scripts/build_places.py  rebuilds windroute/data/places.tsv.gz from a GeoNames download
docs/             archive/ (finished work plans), brand/ (Discord icon)
templates/        base (head + reading layout for about) / _macros (brand, credits) / app (map
                  shell) / _stage (map overlays) / index (form) / results / share / about
static/           style.css (all styles, light + dark) / app.js (form, address search,
                  recent starts) / map.js (basemaps, routes, selection, elevation, wind arrows)
                  / wind.js (wind field + ride model ported from Python) / rwgps.js (Send to Ride with GPS
                  button) / share.js (share-link
                  encode/decode + shared page) / shell.js (panel scroll-edge state, iOS
                  :active fix) / vendor/ (Leaflet 1.9.4) / out/ (generated
                  GPX, gitignored, swept hourly)
run.bat           double-click launcher; self-builds/repairs the venv (see gotchas)
Procfile          prod start command for a host (uvicorn asgi:app ...)
README.md         user-facing: how it's used (site, connector, club), hosting env vars, CLI
GAME_PLAN.md      next steps + status log
requirements.txt  deps
```
**Design rule:** every front-end (CLI, web, Discord) is a thin layer over
`planner` (orchestration) + `engine`/`render` (logic + output). Never reimplement the
pipeline in a front-end — `plan_routes` is the one place it lives.

---

## Features built (all DONE + verified)

- **Region archetype classifier** (`regions.py`, work-plan Task 1 — DONE): `classify_region((lat,lng))`
  labels the country around a start as `grid-farmland`, `forested-rolling`, `mountain`,
  `suburban-sprawl`, `coastal`, `arid-open`, or `unknown`, returning a `RegionProfile`
  (archetype + confidence + raw feature vector). Features come from ONE Overpass read
  (road density + class mix from highways; farmland/forest/built-up/water AREA fractions via
  shoelace on land-use/natural polygons; coastline length) plus ONE keyless Open-Meteo
  *elevation* read for coarse relief (range + std over a grid). `classify_archetype(features)`
  is a **pure** prioritized decision list (offline unit tests in `tests/test_regions.py`).
  Cached per ~0.1° cell so repeat plans in an area don't re-fetch. Verified live: Champaign IL
  → grid-farmland, Aspen CO → mountain, Naperville IL → suburban-sprawl, Outer Banks → coastal,
  rural NV → arid-open. Surfaced via the CLI `classify` command, `plan --classify` and a web
  checkbox; with the option on it also adapts the tuning (Task 2, next). Degrades to `unknown` (low confidence) on any
  fetch failure rather than aborting a plan.
- **Archetype-keyed weight + shape tables** (work-plan Task 2 — DONE): the route scorer,
  loop geometry, default shapes, and quiet-zone scoring now adapt to the region archetype.
  `engine.RouteWeights` + `WEIGHTS_BY_ARCHETYPE` (route-score tunables), `LOOP_GEOM_BY_ARCHETYPE`
  (n-gon side counts + detour — curvier loops for mountain/forest), `SHAPES_BY_ARCHETYPE`
  (mountain/forested drop the grid-only `rectangle`), and `zones.ZoneWeights` +
  `ZONE_WEIGHTS_BY_ARCHETYPE` (farmland in the grid, **forest/water** signals added for
  hills/coast). Helpers: `engine.weights_for / loop_geom_for / shapes_for`, `zones.zone_weights_for`.
  Threaded through `plan_routes` (it derives them from `region.archetype` and passes them to
  `generate_candidates(loop_geom=)`, `evaluate(weights=)`, `find_ride_zone(archetype=)`).
  **Regression-safe:** the `grid-farmland` row is built FROM the existing constants (single
  source of truth) and `unknown`/`None` fall back to it, so the default path (classify off) is
  byte-identical — `weights_for(None) is weights_for("grid-farmland")`, and grid-farmland's zone
  Overpass query is unchanged (forest/water only fetched when an archetype uses them). Adaptivity
  is still **opt-in behind `--classify`** for now (regression-trivial + keeps the flaky Overpass
  read off every plan's critical path); flipping to default-on is a one-line change once the
  Overpass mirror-fallback hardening lands. Offline invariant tests in `tests/test_weights.py`
  (grid-farmland == constants, default path identical, mountain drops rectangle, etc.); live-verified
  that per-archetype zone scoring shifts the chosen direction (forest/coast vs farmland). **Non-grid
  rows are a deliberately conservative FIRST PASS — calibrate against real rides later (Task 8).**
- **Road vs. gravel asymmetry** (work-plan Task 3 — DONE): ride type is now a first-class weight
  profile, and `evaluate` has **no ride-type `if` in its formula** — it's fully weights-driven.
  - **3a Two profiles:** `engine.ROAD_WEIGHTS` / `GRAVEL_WEIGHTS`; `engine.as_gravel(rw)` derives the
    gravel profile from any road one (so archetype tuning still composes). `w_wind` is now a
    RouteWeights field (road 1.0 / gravel 0.55 — wind matters less on gravel). `weights_for(archetype,
    ride_type)` picks + transforms.
  - **3b Gravel-seek reward:** road keeps the convex gravel **penalty**; gravel swaps it for a
    **seek reward** (`engine._gravel_seek_reward`): ramps to full by `gravel_seek_lo` (0.5), holds
    across the band to `gravel_seek_hi` (0.75), then tapers (floored at 0.7) — so a ~30% gravel area
    still returns a sane route. No-op on road rides (`gravel_seek=0`).
  - **3c Quality grading:** `surface.classify_quality_tags` + `OverpassSurface.classify_quality`
    bucket OSM `surface`/`tracktype`/`smoothness` into **good** gravel (fine_gravel/compacted/grade2-3,
    a gravel-ride bonus) and **bad/unrideable** (mud/ground/sand/grade5/awful smoothness), the latter
    **hard-avoided for BOTH ride types** (`w_unrideable=2.5`). New `Candidate.good_gravel_frac` /
    `unrideable_frac`, set by the planner's OSM surface steps. Live-verified: a route on a good-tagged
    way reads (1.0, 0.0); on a bad-tagged way (0.0, 1.0).
  - **Regression-safe:** the grid-farmland ROAD profile is unchanged (gravel-seek/good/unrideable
    terms are 0 there, and `unrideable_frac` is 0 without OSM quality data), so the default road path
    stays byte-identical. Quality grading only bites under `--surface-source osm|both` (like bike
    lanes). Gravel scoring DID change (it was never validated — only road rides were). Display: CLI
    table flags good gravel `+Ng` / unrideable `!N`, option reasons + web cards/table show them.
- **Volume-first busy reframe** (work-plan Task 4a — DONE): the arterial penalty is now
  **corridor-normalized**. `evaluate(..., busy_baseline=)` charges busy only on arterial mileage
  ABOVE the corridor's *unavoidable* level (the quietest candidate's `busy_frac`), plus the free
  band — so a region whose quietest available roads are still somewhat busy doesn't tank every
  route; the relatively-quietest still wins. `plan_routes` sets `busy_baseline = min(busy_frac)`
  across the candidates **only when `--classify` is on** (the adaptivity switch), and adds a note
  when arterials look unavoidable. Default (classify off) `busy_baseline=0.0` -> the absolute
  penalty, **byte-identical**. NOTE: this means a grid-farmland plan WITH `--classify` can differ
  very slightly from without when there's an unavoidable arterial (intended — more correct); the
  regression guarantee is specifically the classify-OFF default path. **Task 4b (real AADT) is
  deferred to Task 5** — the work plan defines it as an optional surface-provider, so it lands with
  the provider registry. The class proxy (ORS waytype-1 / OSM busy classes) stays the universal
  baseline.
- **Surface-provider registry + graceful degradation + Overpass mirror-fallback** (work-plan
  Task 5 — DONE):
  - **Registry:** OSM `surface=*` (`OverpassSurface`) is the UNIVERSAL baseline; optional
    region-specific sources (state DOT layers, county GIS, AADT — Task 4b) plug in as
    `surface.SurfaceProvider` subclasses gated by `applies_to(lat,lng)` (admin boundary).
    `surface.REGIONAL_SURFACE_PROVIDERS` (empty by default) + `regional_providers_for(lat,lng)`;
    `plan_routes` runs the applicable ones after the OSM baseline, so adding/removing one changes
    only that region's reads. **No concrete regional providers shipped** — the mechanism is the
    deliverable; this is the home for Task 4b AADT and future state providers.
  - **Graceful degradation:** `OverpassSurface.coverage()` = share of the route within range of an
    OSM-surface-tagged way. `PlanResult.data_confidence` ∈ {`ok`, `low`, `ors-baseline`} via
    `planner._surface_confidence` (LOW_COVERAGE_FRAC=0.25). Thin OSM coverage (or a failed lookup)
    under `osm`/`both` -> `low` + a user-facing note ("treat gravel figures as a rough hint");
    `ors` mode -> `ors-baseline` (no nag). CLI renders the low note in bold yellow; web shows it in
    notes. A foreign/low-coverage start now returns a route PLUS an honest low-confidence flag.
  - **Overpass mirror-fallback:** `surface.overpass_json(query, timeout, url)` tries
    `OVERPASS_MIRRORS` in order (overpass-api.de -> maps.mail.ru -> kumi.systems). ALL Overpass
    reads (surface, regions, zones) go through it, so the frequent overpass-api.de 504s no longer
    sink a read. Live-verified: a default `classify_region` succeeds via a mirror when the primary
    is down.
- **Local-search candidate refinement** (work-plan Task 6 — DONE, opt-in `--refine`):
  `engine.refine_candidate` hill-climbs a waypoint-built candidate (loop/rectangle, which now
  carry their `Candidate.waypoints`): nudge each interior corner a small step, re-route that loop
  via ORS (`_candidate_from_waypoints`), and KEEP a move only if it raises the **full** objective
  (a `score_fn` supplied by the caller, so the non-additive surface/wind/quiet score is honored per
  move) AND length stays within tolerance. `planner._refine_candidates` builds that `score_fn` —
  reusing the prebuilt `OverpassSurface` index + correction cache (no extra network) so refined
  routes are scored on the SAME basis as the seeds — and refines the top `REFINE_TOP` (2) candidates
  at `REFINE_CALLS_EACH` (5) ORS calls each. Runs after `evaluate`, before `select_route_options`;
  then re-evaluates. **Not** textbook edge-2-opt: public ORS exposes no per-edge control (that's
  Task 7), so the achievable local move is corner-nudge + re-route. **Regression-safe:** off by
  default (`refine=False`) → none of it runs, behaviour identical; the seed's own `total_score` is
  the baseline so its one-time corrections aren't double-applied. Budget: adds ≤ `TOP*CALLS_EACH`
  (~10) ORS calls only when `--refine` is set. Offline tests (`test_weights.py`: improves within
  budget, length cap, skips non-refinable).
- **Wind-biased routing** (work-plan Task 7) — **REMOVED in the 2026-06 shape cleanup.** The `wind`
  shape and the whole `valhalla.py` seam below were deleted as redundant/confusing (see "Route shapes"
  above). Kept here only as historical context for *why* a self-hosted router would be needed if
  per-edge wind biasing is ever revisited. The code described below no longer exists.
  - **`wind` shape (stopgap, DONE, opt-in `--shapes wind`):** rides headwind-OUT to a turnaround
    (`engine._make_wind_loop`), then routes home AVOIDING the outbound corridor via ORS
    `avoid_polygons`, so the tailwind return takes **different roads** — the strategy the owner
    rides by hand (recovery.gpx). The corridor is `engine._corridor_multipolygon` — a MultiPolygon
    of small squares sampled along the outbound, **excluding** boxes within a clearance of the start
    / turnaround so the return's endpoints aren't trapped (ORS 2010). Falls back to a plain return
    if the avoided route is unroutable. `_ors_directions` gained an `avoid_polygons` arg. Opt-in
    (in `SHAPES` + `shapes_for`'s always-set, NOT a default), so default plans are unchanged; costs
    2-3 ORS calls per `wind` seed. Verified offline (corridor excludes endpoints; return leg gets
    the avoid; fallback path); the live "different roads" check needs an ORS key.
  - **Valhalla full version (`windroute/valhalla.py`) — gated + EXPERIMENTAL, off by default.**
    `enabled()` is True only when `WINDROUTE_VALHALLA_URL` is set; otherwise the app routes entirely
    on ORS and none of it runs. When enabled, the `wind` shape's outbound corridor comes from
    Valhalla (re-traced through ORS for surface/waytype extras); any failure falls back to ORS.
    **Honest caveat:** untested against a live Valhalla (none available), and TRUE per-edge wind
    biasing needs a **custom Valhalla costing model** — stock `bicycle` costing has no bearing-vs-
    wind term. So this is the ready-to-wire seam, not a verified feature; the wind line still comes
    from the turnaround geometry. (ORS `weightings.quiet` is a verified public-API no-op — why a
    self-hosted router is needed at all.)
- **Region-aware tuning validation** (work-plan Task 8 — DONE, analysis + review only):
  `learn` now clusters the trip history geographically (`learn.cluster_trips` /
  `cluster_profiles`, pure greedy clustering by trip start within `CLUSTER_RADIUS_KM`=30) and the
  CLI prints a per-region table (center, trips, archetype, median distance, top directions),
  classifying each cluster's centroid via `regions.classify_region` (network; skipped under
  `--no-surface`). It saves the dominant region's archetype to `~/.windroute/region_profile.json`
  (`learn.save_training_region` / `load_training_region`). At plan time, when `--classify` is on,
  `plan_routes` compares the start's archetype to that saved training archetype and, if they differ,
  appends a one-line note (`learn.region_mismatch_note`): "weights tuned from rides in {X} country,
  but this start looks like {Y} — results may be off." **No weights change automatically** (the
  owner deliberately chose analysis + review over auto-retune). `trip_features` now also records each
  trip's `start` coord (for clustering). Offline tests in `tests/test_learn_regions.py`.
- **Wind scoring:** `wind_score` rewards headwind on first half / tailwind home.
- **Distance tolerance:** `-t/--tolerance` free buffer band; only excess is penalized.
- **Elevation fix:** `engine._smoothed_ascent` (interpolate SRTM nodata, median +
  moving-average filter, hysteresis) — raw ORS ascent was wildly inflated on flat IL.
  Nodata = exactly 0.0 (ORS's dropout) or below `NODATA_BELOW_M` (-500, SRTM voids); real
  ground below sea level counts (it used to be thrown away as nodata, Oct 2026).
- **Ride cap:** 250 km (`routing.MAX_RIDE_KM`). The old 100 km cap was ORS's limit for its
  `round_trip` option, which no shape uses any more. The wind field covers -1..+16 h.
- **Route shapes** (`--shapes`, default `loop,lollipop,rectangle`): loop, lollipop,
  **rectangle** (long leg into wind / short crosswind jog / long parallel leg home —
  owner loves these in grid country), out-and-back (opt-in). Directional shapes aim
  into the wind first. **All shapes are built from explicit geometric waypoints** (see
  "Clean geometric routing" below) — no ORS `round_trip` at all.
  - **Shape cleanup (2026-06):** the old `roundtrip` (deprecated ORS round_trip — the
    tangle-prone predecessor of `loop`) and the experimental `wind` shape were removed
    as redundant/confusing. The whole tool is wind-smart, so a shape *named* "wind"
    misled, and its headwind-out/different-roads-home benefit is already what a good
    `loop` plus the "stronger wind line" alternative deliver. Removing `wind` orphaned
    `_make_wind_loop`, `_corridor_multipolygon`, the `avoid_polygons` ORS arg, `_thin`,
    and the whole `valhalla.py` seam (its only caller) — all deleted. Remaining shapes:
    loop / lollipop / rectangle / out-and-back (+ internal `staging`).
- **Three route options** (`engine.select_route_options` -> `RouteOption`): the plan
  returns **1 recommendation + 2 alternatives**, each leading on a *different* benefit
  (stronger wind line / quieter roads / more bike lane / closer distance) and a
  genuinely different RIDE — different shape, a couple miles longer/shorter, or mostly
  different roads (measured by `_route_overlap`, a ~100 m grid-cell overlap). NOT just
  the 2nd/3rd-best scores (near-clones of the winner), and NOT a different *direction*
  (same good country is fine). An axis is only used if a candidate beats the pick on it
  by a margin; leftover slots fall back to "most different roads/shape/length". CLI
  writes the pick to `<out>.*` and alternatives to `<out>-alt1/-alt2`. Pure, no refetch.
- **Clean geometric routing** (replaced ORS `round_trip`, which scattered via-points
  that tangled and spurred onto perpendicular roads): `loop` is now a polygon routed
  point-to-point through corners around the start (`_polygon_loop_waypoints` /
  `_make_polygon_loop`); `lollipop` and `staging` use the same polygon for their candy/
  destination loop, anchored at the stem's real routed endpoint. Clean by construction.
  Backstops still applied: `_strip_backtracks` removes ORS's little A->B->A stub spurs
  per leg (tol 5 m, before any out-and-back concatenation so a deliberate retrace is
  preserved), and a **tidiness penalty** (`W_TIDY=0.4`, free band 0.10 self-crossings/km
  via `_self_intersections`) demotes any tangled candidate so the cleanest seed wins
  (`Cross` column in the table). `--candidates` default 12 (more seeds to pick from).
  **Crossings vs touches (Oct 2026):** `_self_intersections` used to count every point two
  passes SHARE as a crossing (a recorded out-and-back stem read 11; it has 1). Now: open
  crossings must strictly split each other, and where passes meet (one shared point or a
  shared stretch) it counts only if the second pass comes in on one side of the first and
  leaves on the other (`geometry._side_of`). Re-check on 21 real routes: no real crossing
  lost; the dropped ones were touches, a return merging onto the outbound road, and a
  duplicated point. Tests: `tests/test_self_crossings.py`.
- **Surface sources** (`--surface-source ors|osm|both`): ORS buckets (baseline, free),
  OSM/Overpass tags (finer for gravel), or `both` (cross-check, flags disagreements
  >10%). Road rides show "Gravel %" (= confirmed unpaved); gravel rides show "Unpaved %".
- **Road gravel penalty:** linear + convex on confirmed `unpaved_frac` — a half-gravel
  "road" route can't be saved by a great wind line. Only penalizes KNOWN gravel.
- **Busy-highway avoidance:** penalizes time on ORS waytype 1 ("State Road" = US-highways)
  beyond a 5% free band. `busy_frac`; the "Hwy %" column shows busy + poor (below).
- **Bike-suitability / busy arterials** (Oct 2026): every ORS call also asks for the
  `suitability` extra (0-10 bike rating). `Candidate.poor_road_frac` = share rated
  <= `SUIT_POOR_MAX` (5) that is NOT a State Road, so US highways aren't charged twice.
  Calibrated on real plans: big arterials (Cermak, Roosevelt, Mannheim, Laraway, US
  52/150) are 5, streets 8, paths 9, rural county roads 7 (good riding: NOT penalized).
  Scored as `W_POOR=1.0` x share beyond `POOR_FREE_FRAC=0.02`; a gentle nudge (top picks
  unchanged in before/after runs). Cards/table "busy road" % shows busy + poor. A
  "quiet" road correction clears it like it clears busy.
- **Fast roads** (Oct 2026, GAME_PLAN item 4): `planner._apply_fast_roads` builds
  `surface.FastRoads` (one Overpass read, `deadline_s=30`) and sets
  `Candidate.fast_road_frac` = share ridden ON roads with OSM `maxspeed` >= 45 mph
  (`FAST_MPH`) or `lanes` >= 4, minus busy + poor (already charged). "On" means the
  route's ORS road name contains the OSM name or ref; unnamed OSM ways are ignored,
  so side paths next to fast roads don't count. 40 mph roads (Lincoln Ave, Urbana)
  are fine on purpose. Scored `W_FAST=1.0` beyond 2%. Overpass failures leave it at
  0 with a planner note; `plan_routes(fast_roads=False)` skips it. Refine reuses the
  index; a "quiet" correction clears it.
- **Numbered state / US routes** (Oct 2026, from the owner's Oct 11 Champaign ride, which
  swapped 2 mi of IL 47 for a parallel county road): a route number means "main road"
  whatever the speed limit. The fast-roads Overpass read also fetches trunk/primary/
  secondary ways with a `ref`; `surface.route_tier` sorts them into `national` (US / I
  routes; elsewhere trunk/primary), `state` (US state codes like IL 47, SR, M-, K-;
  elsewhere secondary) and `town-state` (a state route posted <= 35 mph). County refs
  (CR / CH) are skipped: OSM tags some quiet county roads secondary. ORS's "State Road"
  waytype did NOT catch IL 47 (it came back as 0% busy). Scoring: US routes `W_NATIONAL=2.0`
  beyond 1% (avoided in town too), state routes `W_STATE=1.5` beyond 2%, in-town state routes
  `W_TOWN_STATE=1.0` beyond 5% ("a little is okay"). **Each stretch is charged once:**
  `routing.RoadName` (a str subclass) carries ORS's waytype + suitability on every cue-sheet
  name, so it survives splices/reversals/spur cuts, and `planner._set_traffic` puts each
  stretch in one bucket: numbered route > busy State Road > poor (suit <= 5) > fast. This
  per-stretch accounting also fixed the old fast share (total fast minus total busy/poor),
  which under-counted: e.g. 2.3 mi of W Bradley Ave (45 mph) west of Champaign now counts as
  fast. Candidate.traffic_frac sums every bucket for the "busy road" displays. Tests:
  `tests/test_numbered_routes.py`.
- **Turns + bike markings** (Oct 2026, same Oct 11 ride: the plan left town through a
  15-turn maze; the owner rode John St, sharrows + a lane, in 4). Why: ORS rates bikes by
  road CLASS (Bradley Ave's painted-lane stretch, a secondary, is 5/10 like IL 47; John St
  and every side street are 8) and charges nothing for a turn, so ties go to a hair-shorter
  maze. ORS's road-bike profile gave 4 turns but via Springfield Ave (US 45/150). Fixes, in
  scoring only (we can't reweight public ORS): **turn penalty** `W_TURN=0.2` (0.16 until Dec 22) per left/right
  cue per km beyond `TURN_FREE_PER_KM=0.5` (0.8/mi; the owner rode 0.67/mi, generated routes
  0.8-2.8/mi, 2-4/mi near home) - counted with `cues.make_cues` in `evaluate`
  (`Candidate.turns`). **Bike markings** from the same background Overpass read
  (`surface.bike_markings`, `RoadKind`): a painted lane counts ONLY on a busy road (OSM main
  class or ORS-poor): that stretch isn't charged poor and earns `W_BIKELANE=0.3`
  (`busy_lane_frac`); sharrows earn `W_SHARROW=0.3` anywhere (`sharrow_frac`). Owner wanted
  these as a nudge against turns, not a pull (10% sharrows = +0.03). This REPLACED the old
  flat lane bonus (0.6, any lane, only under `--surface-source osm`); `bikelane_frac` is still
  measured there for cards + the lanes option. Cards show "N turns" (warn > 1.5/mi) and
  "% bike lane / sharrows"; the compare table has a Turns column. Re-rank check: top picks
  unchanged in Champaign/Mokena/Naperville; less-turny routes climb (Mokena 0.8/mi rectangle
  #4 -> #2). Tests: `tests/test_turns_and_markings.py`.
- **Reliable road lookup** (Oct 2026). Speed limits, route numbers and bike markings all
  come from ONE background Overpass read, so it must land. On 2026-10-12 every mirror
  504'd it. Fixes: (1) **declare a small budget**: Overpass admits queries by the
  time/memory they DECLARE, default 512 MB; the road query now sends `[timeout:12]
  [maxsize:32 MB]` (`FAST_QUERY_S`, `FAST_MAXSIZE`; answer is ~1.2 MB) and went from 504s to
  accepted in ~2 s every time. (2) `overpass_json` treats a 200 with a "runtime error"
  remark as a failure (`OverpassIncomplete`) - it used to return the partial/empty list and
  the cache kept it for 24 h. (3) Mirror health: a mirror that failed goes last for 10 min
  (`MIRROR_COOLDOWN_S`). (4) `hedge_s` (road read only, `FAST_HEDGE_S=6`): no answer yet ->
  also ask the next mirror, first answer wins; heavy optional reads stay one at a time.
  (5) `cached_fast_roads` joins a lookup already running for the area. (6) **Prefetch**:
  the plan form POSTs `/prefetch` (lat, lng, km; per-IP rate limit) when the map area /
  picked start / distance settles (`app.js`, `wr:moved` from `map.js`), so the read is
  usually done or in flight before Plan is pressed. Live: Champaign plan 5.6 s WITH road
  data, after the same plan earlier ran without it. Not done: the zone / region / OSM
  surface reads still declare the default memory - add a maxsize there if they 504 too.
  Render's free tier forgets the in-memory cache when it sleeps, which prefetch offsets.
  Tests: `tests/test_overpass_reliability.py`.
- **Plan speed** (Oct 2026): a slow plan was ~35 s, almost all of it waiting on outside
  services (Open-Meteo 17.8 s and Overpass 11.6 s in a bad moment; ORS ~4-5 s; our code
  ~0.5 s). Now: (1) the speed-limit lookup starts right after geocoding for the ride's
  reach (`planner._start_fast_roads`, 0.4 x distance + 1 km) and runs alongside wind +
  ORS; after the routes are ready the plan waits at most `FAST_WAIT_S` (5 s) and a
  slower lookup keeps running to fill the cache. (2) Caches shared by every plan in
  the process: speed limits per area for 24 h (`surface.cached_fast_roads`, boxes
  snapped to 0.05 deg), Open-Meteo forecasts for 20 min (`wind._open_meteo_hourlies`;
  the wind ring radius is rounded to 5 km so replans at a nearby distance hit it).
  (3) Open-Meteo gets two 6 s tries, NWS fallback calls 10 s. Typical plan now ~6-9 s,
  mostly ORS. The hosted site is kept awake by an UptimeRobot pinger (owner set up).
  Dec 2026: a PICKED start's `/prefetch` (`exact: true`) also warms its wind forecast
  (`wind.prefetch_forecast`; a map-area point wouldn't match the plan's start, so it
  skips that), and concurrent fetches of the same forecast join one request
  (`wind._forecast_inflight`). `classify` starts alongside the wind fetch, and refine
  climbs its top seeds in parallel (same result order). Tests: `tests/test_plan_speed.py`.
  Every plan logs `plan ok: N ORS calls ...; geocode 0.31s, wind ..., total 5.70s`
  (`PlanResult.timings` via `planner._Stopwatch`); `app.logger` is set to INFO so it
  shows on Render (Flask hid INFO before, so the old "plan ok" line never appeared).
- **Address search** (Dec 2026): OSM lacks most residential house numbers, so a typed
  "1004 W Clark St" got only the street (or "1004" on another street/state). Now a
  US house-number query with no exact match asks the free **US Census geocoder**
  (`geocode._census_from_photon`) for that number on the Photon street(s) matching
  the typed street (`street_core` / `same_street` / `exact_address`), up to 2 towns in
  parallel (Clark St runs through Champaign AND Urbana). If Photon didn't return the
  street, the street alone is looked up near the map first (~3 s total, ~2 s with the
  town typed). The typed-address Plan path uses the same check, so it no longer
  accepts "1004 W Main St" for "1004 W Clark St". House-number queries skip the
  Open-Meteo town fallback; Photon timeout 5 -> 3 s. Outside the US: unchanged.
  Tests: `tests/test_address_search.py`.
  **Photon fails on the hosted site** (found 2026-12-17: routes.illinicycling.org
  `/suggest` gave Open-Meteo-format town labels and [] for every street address;
  Photon answers 403 to some clients, so Render's IP is likely refused). Failures are
  now logged (`Photon address search failed (<status>)`, once a minute). Backup that
  needs no Photon: `geocode._census_direct` asks Census with the typed text, and if
  no town was typed, again with the map's state (`_state_at`, Census coordinates ->
  state, cached per 0.1 deg cell). Street candidates are ranked by `_street_coverage`
  so "Harbor Lane" no longer rides along with "Harbor Point Lane". Outside the US
  with Photon down, only town names work: a keyed autocomplete (Geoapify / LocationIQ
  free tier) would be the next step if that matters.
  **Type-ahead from the browser (2026-12-17):** the page now asks Photon
  itself (Photon sends `Access-Control-Allow-Origin: *`; CSP gained
  `connect-src 'self' https://photon.komoot.io`; the About page says so), in parallel
  with `/suggest`, and shows whichever answers first. Photon's lat/lon bias is too weak
  for half-typed addresses ("12 harbor po" -> Hong Kong, England...), and the leading
  house number derails it, so a second Photon call asks for the street part alone inside
  the rider's area (`bbox`): the map once zoomed to >= 8, else (fresh page, map on
  the whole country) the last picked start from localStorage (`area()`). A US street found that way is handed to
  `/suggest?...&street=&city=&state=&cc=` so Census can try that exact number on it
  (`suggest_places(street=)`); only the exact hit is kept from that call. **Auto-pick:**
  the top suggestion is highlighted (Enter takes it) when it has the typed house
  number on the typed street, is in that area (or in a town that was typed), and is
  the only such match ("1004 w cla" = Clark or Clay -> nothing highlighted).
  `same_street` now needs every typed street word to match in order (last may be
  half-typed; St/Ln/Ave = Street/Lane/Avenue; suffix optional; town words after the
  street ignored), so "12 harbor po" no longer matches "12 Harbor Pass". app.js mirrors
  it (`sameStreet`). Tests: `tests/test_address_search.py`.
  **Esri first (2026-12-18, merged `search-esri`):** type-ahead now asks Esri's World
  Geocoding Service from the browser (~0.2-0.4 s; finds suburban / lake-lane house numbers
  OSM and the Census miss). Photon, Census and `/suggest` are only asked when Esri fails,
  finds nothing, or lacks the typed house number. A suggestion's point is fetched when it's
  highlighted or picked (Enter pins at once); Plan before then still works because the
  server's `geocode()` and `/suggest` also try Esri first (`_esri_find` / `_esri_best`,
  "real place" match types only), with the old chain behind it. `ESRI_API_KEY` (ArcGIS
  Location Platform) is optional and is sent to the BROWSER (`data-esri-key`), so it must
  be referrer-restricted; without it Esri still answers today. CSP `connect-src` allows
  `geocode.arcgis.com`; /about credits Esri ("powered by Esri"). **Inline completion:**
  when the top suggestion continues what's typed (commas optional) and is near the map /
  last start, or is a recent start, the rest shows in grey; Tab or → takes it. Recent starts
  match St/Ave/Ln spelled either way and replace older entries for the same spot.
  Tests: `tests/test_esri_geocode.py`, `tests/test_address_search.py`.
  **House number nobody has (2026-12-18):** picking the street of a typed address whose
  number no source knows keeps the number in the name, zooms to the street and asks for a
  click on the house; that click keeps the address as the pin's name and saves it to recent
  starts, so the next search finds it at once, at the door. Late lookups no longer reopen
  the list after a pick.
- **When field (2026-12-18, `static/app.js`):** the start time defaults to the next quarter
  hour a few minutes out (it used to show the hour already gone: 3:48 gave 3 PM), kept fresh
  while the page sits open and re-taken at Plan unless the rider chose a time. Quick picks:
  Now, In 1 hr, Tomorrow 7 AM, the next weekend morning. A line under it reads the choice
  back: when, back around (distance / pace), and sunrise/sunset at the start (NOAA
  approximation computed in the browser, no service), with a lights reminder when the ride
  runs in the dark.
- **Open country** (2026-12-21, `exposure.ExposureMap.country_share`): gets suburban rides
  out to farm / forest roads. Read off the same land-cover image as wind exposure (no
  extra lookup): a spot is country when little within 500 m is built up (water counts as
  built). Every route's `country_frac` earns `W_COUNTRY = 0.1` per share (a tie-breaker; 0.4 until 2026-12-22). When a heading
  off the wind reaches 15+ points more country (`scoring.country_aim_bearing`), a wide
  (60+ degree) candidate is re-aimed there and a lollipop + rectangle are added (~3 more ORS
  calls, only then); near-wind candidates are never replaced. "More open country" is an
  option axis (20+ points over the pick, at most 15% busy). **Wind beats roads** (owner,
  2026-12-22): options offered for their roads (country, quieter, bike lanes) need a wind
  score within `ROADS_MAX_WIND_LOSS = 0.5` of the pick's. Don't add ways to trade wind for
  quieter country roads; trying more headings for them was built and dropped. Off with `open_country=False`,
  and no re-aiming for a `ride_area` or a club start. Mokena 30 mi, W wind: top pick 7% ->
  48% country at the same wind score. Tests: `tests/test_open_country.py`.
- **Wind exposure** (2026-12-17, `windroute/exposure.py`): each stretch's headwind /
  tailwind is multiplied by how open the land around it is, from 1.0 (open) down to
  `EXPOSURE_MIN` 0.6 (fully built-up or wooded within `SHELTER_RADIUS_M` 200 m). Source:
  Impact Observatory / Microsoft / Esri 10 m Sentinel-2 land cover (global, CC BY 4.0;
  credited on /about), ONE keyless `exportImage` PNG of raw classes (`renderingRule`
  None, year `LC_YEAR` 2024) for a box of `reach_km` (target/2 + 3 km, 6-60 km) around
  the start, ~2000 px, ~1-1.5 s; classes -> shelter (built 7 / trees 2 full, flooded veg
  4 half, rangeland 11 a fifth), Pillow BoxBlur, then `factor(lat, lng)`. Cached (8 maps,
  a covering map is reused) with in-flight joining; fetched in the background right after
  geocoding and by `/prefetch` for a picked start, so it's ready by scoring time
  (`exposure` lap ~0 s). Attached to a per-plan COPY of `Wind` (`Wind.exposure`; the
  forecast object is cached and shared), so `evaluate` + refine pick it up; missing
  (fetch failed / >3 s) = everywhere 1.0 = the old score, byte-identical, with a note.
  Scoring: `_ride_segments` keeps the raw component too; the score uses the felt one over
  the RAW mean wind met, so taking the headwind in town and the tailwind in the open
  scores higher, and an all-in-town route gets less wind credit (the wind matters less
  there). Displayed "x mph headwind out" stay the forecast's. Rejected sources: OSM
  building counts per tile (clean split, 0-76 farm vs 300-1000 town per km^2, but
  Overpass took 35-45 s for ANY query shape that night), OSM tree nodes (mapper zeal:
  campus 1000+/tile, east Urbana ~0), ORS waytype "Street" (rural county roads are tagged
  residential), ESA WorldCover WMTS (Terrascope dropped connections). Before/after on real
  plans (7-8 mph W wind): NW Champaign #1 changed (a rectangle with more open country on
  its tailwind leg); Urbana/Mokena all-in-town routes lost some wind credit. Tests:
  `tests/test_wind_exposure.py`.
- **Spur trimming** (Oct 2026, GAME_PLAN item 5): `routing._trim_spurs` cuts "ride in and
  straight back out" stretches from every built route except out-and-back (whose return
  is one deliberate retrace). It pairs points at EQUAL DISTANCE before/after a fold (not
  by index: a divided road's two carriageways have different point counts) and calls
  it a spur while the pairs stay within `SPUR_TOL_M` (50 m, carriageways are ~40 m apart)
  for at least `SPUR_MIN_M` (60 m). It rejoins at the closest pair of points across the
  two sides, so it never cuts a corner. `_strip_backtracks` still runs first per ORS leg
  (exact retraces only). Causes it catches: the lollipop stem/candy join, dead ends with
  turning circles, U-turns on divided roads. ORS calls also send
  `options.avoid_features = [ferries, steps, fords]`.
- **Bike paths** (separated multiuse trails, ORS waytype 4/6/7): penalty is on the
  **longest *contiguous* path run** (`path_run_frac`) beyond `PATH_RUN_FREE_FRAC` (0.25),
  NOT total path mileage — the owner uses trails as connectors to reach good riding, not
  as the ride. So short trail segments stitching roads ride free; one long stretch (e.g.
  an out-and-back on a trail) gets hit. `W_PATH=0.6`. Run measured by `_waytype_run_km`
  (ORS positional `extras.waytype.values`) / `OverpassSurface.path_run_frac` (OSM).
  **Since Dec 22, 2026 road rides also pay for the TOTAL share past 15%** (`W_PATH_SHARE`
  0.8, owner's request after 26-39% path road options in the suburbs; below 15% is still
  free). When too few candidates keep under it, 3 more are routed with `cycling-road`
  (`_less_path_candidates`; no extra calls elsewhere). `max_path_pct` sets the limit. The
  weight stays under the busy-road ones and `_too_busy` keeps the path when the way round
  is busier; the note says why. The limit holds for every option, not just the pick
  (`_under_path_cap`, `_keep_path_limit`): fewer options rather than ones over it. Without
  `max_path_pct`, alternatives may go 15 points over; those carry `over_path_limit` and
  `path_note`.
- **Bike lanes** (on-road `cycleway=*` tags — invisible to ORS, OSM-only): measured as
  `bikelane_frac` ("Lane %" column, lanes option; only under `--surface-source osm|both`).
  The SCORED bonus is now the Oct 2026 markings rule (painted lane on a busy road
  `W_BIKELANE=0.3`, sharrows `W_SHARROW=0.3`; see "Turns + bike markings"), which
  replaced the old flat 0.6 any-lane bonus.
- **Learn from Ride with GPS history** (`rwgps-login` / `import` / `learn`): import recorded
  trips, measure the scorer's features on them + geometry it doesn't model (distance, outbound
  direction, shape via RWGPS `track_type`, real surface/path-run/lane fractions, and actual
  into-the-wind behaviour via historical-wind backfill), and print a profile + suggested
  weight changes. Walks/hikes/indoor auto-excluded (RWGPS `activity_type`/`stationary`);
  `--all-activities` to include. Read-only: never edits weights. See findings below.
- **Send to Ride with GPS** (Oct 2026): a card button (web) and `plan --to-rwgps best|all`
  (CLI) upload a route's GPX to Ride with GPS.
  - **Which account:** the hosted site uploads into a separate **projects** Ride with GPS
    account (signed up through the owner's project Google account), NOT the owner's
    personal account. The owner opens those routes from their personal account and sends
    them to their head unit from there, which only works when the route is **public**, so
    `rwgps.send_route` sets `visibility="public"` right after each upload (a failure there
    comes back as a `note`, since the route already exists).
  - **Render secrets:** `RWGPS_API_KEY` + `RWGPS_AUTH_TOKEN` for the projects account turn
    the button on (without them it's hidden and `/rwgps/send` 404s). The local
    `~/.windroute/rwgps.json` from June 2026 is probably the owner's *personal* account, so
    the projects account needs its own key + token (owner runs `rwgps-login` for it).
  - **Setup gotchas (hit on 2026-10-08):** in Render they must be **Environment
    Variables**, not Secret Files (those become files under `/etc/secrets/`, which the app
    doesn't read). The auth token is NOT the "API secret" shown next to the key (that's for
    OAuth): create it on the API client's page in Ride with GPS while signed in as the
    projects account. That account signs in with Google, so it has no RWGPS password and
    `rwgps-login --email` can't mint a token for it. A wrong token gives
    `HTTP 401 {"errors":["Failed to authenticate the request"]}` on the upload.
  - **Passphrase is optional** (`RWGPS_SEND_PASSPHRASE`). The owner chose to leave it unset
    (Oct 2026): it's a throwaway account and they're nearly the only user, so flooding isn't
    a worry. The per-IP rate limit could be dodged until Dec 22, 2026; told that, the
    owner still chose to leave it unset. Uploads are public, so `rw_desc` and the uploaded TCX leave out the start's
    address and the start time (the line itself still begins at the start). If junk routes ever show up, set the secret: the
    button then asks once and keeps it in localStorage (`wr.rwgps.pass`, dropped on a 403).
  - The server remembers GPX -> route URL, so a second click doesn't make a duplicate.
  - **Turn cues:** a GPX track has none, so uploads are TCX with CoursePoint cues.
    `_ors_directions` asks ORS for steps (`instructions: True`) only to get a road name
    per point (`_step_names`); `Candidate.road_names` is kept aligned with `coords`
    through backtrack stripping and stem reversal (`_reversed_names`, aligned with
    `coords[::-1]`). `cues.make_cues` then puts a cue wherever the road changes (plus
    turnarounds), with left/right from the bend on the FINAL line, so reversed stems get
    mirrored turns. `/plan` writes `<token>-<i>.tcx` beside each GPX; `/rwgps/send`
    uploads that twin when present. The Download button is still plain GPX.
- **Corrections cache** (`mark` / `corrections` / `forget`): record personal ground
  truth (a road is really gravel / really busy) via GPX, points, or `--between`/`--to`;
  applied on top of surface data on every plan.
- **Road-notes bulk import** (`roads-import <file>`): edit a plain-text file of roads
  (`<tags>: A -> B`, tags = gravel|paved|busy|quiet, combinable) and import them all into
  the correction cache at once — the ergonomic front door to `mark`. `corrections.parse_road_notes`
  is the pure parser (returns entries + per-line errors); the CLI geocodes each endpoint pair,
  routes A->B (same path as `mark --between/--to`), and adds it. Missing file -> writes a
  commented template (`ROAD_NOTES_TEMPLATE`). Imported records carry `source="roads-import"` +
  `origin=<file>` so re-running RE-SYNCS that file (replaces its prior entries; `--append` keeps
  them). Key gotcha: a line gives two ENDPOINTS, not a road name — the trace follows whatever
  ORS routes between them, so pick close endpoints on the road (addresses / `lat,lng` pins;
  bare road names geocode unreliably). Penalty scales with distance ridden ALONG a marked
  road, so merely CROSSING a marked gravel road costs ~nothing (~84 m flagged at the 40 m
  match radius = ~0.18% of a 48 km ride).
- **Exact start point:** `geocode()` dispatches over (1) `lat,lng` decimal, (2) DMS
  from Google Maps (`41°31'36.3"N 87°52'18.0"W`), (3) street address (Nominatim),
  (4) town / "City, ST" (Open-Meteo).
- **Profile choice:** road rides use `cycling-regular` (NOT `cycling-road`, which
  hard-avoids paths/lanes and kept routes off a paved local rail-trail). Balance
  lives in scoring, not the profile.
- **Auto-detect quiet ride zone + staging** (`--ride-area auto`, a compass direction, or a
  place/`lat,lng`): `zones.find_ride_zone` does ONE Overpass call, buckets quiet grid roads
  + arterials + farmland into 12 directional sectors, scores them (farmland dominant), and
  returns the best sector's centroid — or None. The `staging` shape transits there, loops
  on the wind, and rides home; only the destination loop is wind-scored. `-d` = TOTAL miles.
- **Directional ride-area staging** (`--ride-area south` / `SSE` / `NW` …): stages to the
  best quiet zone *in that direction* instead of geocoding the word as a place.
  `engine.parse_compass` turns a direction word/abbrev into a bearing (returns None for
  non-directions, so real place names still geocode); `find_ride_zone(prefer_bearing=…)`
  picks the best-scoring sector within ±45° and **skips** the standout / already-in-good-
  country gates (the user explicitly chose the way). `auto` and place/`lat,lng` unchanged.
- **Web form UX:** start-point **autocomplete** (addresses + towns via Photon through the
  `/suggest` same-origin proxy; picking a suggestion routes from its **exact coords** and
  shows the address as the label via `plan_routes(location_label=…)`), a **datetime-local**
  start-time picker, and an **ⓘ tooltip** on each advanced option (ride type / surface /
  ride-area / tolerance / candidates). (June version: Esri now answers first, and a fresh form
  opens on this browser's last start; see "Address search".)
- **Responsive address search + safe typed addresses (Oct 2026):** the public Photon server
  takes ~1.5-3.5 s per query, so the field is built to feel instant anyway:
  - `/suggest?q=&lat=&lng=` biases Photon to the form map's center ("Mok" -> Mokena, not
    Mokpo); `suggest_places` caches results 15 min per (query, ~10 km cell) and the response
    is browser-cacheable 10 min.
  - `app.js` keeps a per-page cache and **narrows the closest earlier result list on every
    keystroke** (word-start matching, matched words bold) while the fresh lookup runs; stale
    lookups are aborted; spinner; 120 ms debounce. Focus selects the old text and shows up to
    5 **recent starts** (localStorage). A hint row appears when no suggestion has the typed
    house number.
  - **Submit path:** the form sends the map center (`near_lat/near_lng`) and
    `geocode(place, near=)` tries biased Photon then Nominatim for address-like input. An
    input that **starts with a house number never falls back to a town-name match** (that bug
    turned "233 S Wacker" into the town of Wacker, IL, ~150 km away). If only the street is
    found, the plan runs from it and the planner adds a `start:` note that the results page
    shows as a visible warning (not in the collapsed notes); if nothing is found, the error
    tells the rider to pick a suggestion or drop a pin. Tests: `tests/test_suggest.py`.
- **Descriptive output names:** files auto-name from the ride —
  `render.route_basename(when, dist_km, unit, shape, wind_from_deg)` →
  `jun14-30mi-loop-Swind`, deduped via `render.dedupe_names`. CLI uses them when `-o` is
  omitted (pass `-o` for the old `<out>`/`-alt1/-alt2`); the web app stores files under a
  token but the GPX download link carries this as the browser `download=` name. The GPX
  internal `<trk><name>` is already descriptive.
- **Public-instance hardening + privacy page:** security headers, server-side input clamps,
  per-IP `/plan` rate limit, body-size cap, friendly error messages, and a `/about` page
  (privacy policy + ride-at-your-own-risk / "vibecoded, no warranty" disclaimer). All
  default-on. See "Key decisions" for the CSP posture and the autocomplete-proxy reason.
- **Self-healing `run.bat`:** builds the venv on first run and detects + rebuilds one that
  was synced from another machine (a venv bakes in the creating Python's absolute path, so
  OneDrive-synced copies can't run). Web-only users need only Python + an ORS key.
- **Map-first web UI (Oct 2026):** `templates/app.html` is a full-height shell (side panel /
  phone bottom sheet + Leaflet map); `static/style.css` holds all styles (light + dark tokens).
  Apple-style refresh: system font (no Google Fonts; CSP dropped those hosts), translucent
  header/action bars the panel content scrolls under, press-down feedback, a sliding
  segmented-control thumb, spring easing as a CSS `linear()` curve (`--spring`), and
  fallbacks for reduced motion / transparency / more contrast. Newer touches (details and
  card expansion, toast/overlay entry) are progressive: older browsers just snap.
  Results put every ranked candidate on the map with a card + GPX; select via card, line,
  table, ↑/↓ or the phone carousel. The page payload (`#route-data` JSON) carries routes,
  card fields, the plan header and the wind field. Extras:
  - **Basemaps** (`map.js` `BASEMAPS`, all keyless): Map (muted OSM, inverted in dark mode),
    Cycling (CyclOSM — bike infra on the map), Topo (OpenTopoMap); choice in localStorage.
    CARTO was tried and dropped: its tiles now return "API KEY REQUIRED". New tile hosts
    must also be added to the CSP `img-src` in `webapp.py`.
  - **Wind along the route** (`static/wind.js` + `map.js` `drawWind`): the selected route is
    ridden in the browser through the same `WindField` (IDW + linear time, ported to JS) at
    the rider's pace (`plan.pace_mph`), with the scorer's ground-speed model
    (`WIND_SPEED_EFFECT`/clamps duplicated in wind.js — keep them in sync). Every ~2 mi
    section gets a badge: arrow = where the wind blows then, color = how it hits you
    (head / cross / tail by headwind share of wind speed, |cos| 0.38 cutoff; calm < 3 mph),
    tooltip with mile, time, speed. The same effect is drawn as a strip under the elevation
    profile, and the profile hover reads it out. (An earlier full-map particle animation was
    replaced by this at the owner's request: they want the wind per section of the route.)
  - **Share links** (`static/share.js`, `/share`): top picks (+ the selected route) are
    Douglas-Peucker thinned (4 m), delta-encoded, deflated (CompressionStream) and base64url'd
    into the `#fragment` — no server storage, never expires, server never sees the route.
    ~5 KB for 3 routes. Shared pages build GPX in the browser as a blob: link (an
    `<a download>` isn't CSP-gated; scripts can't fetch() it back under `default-src 'self'`).
- **Club mode (Oct 2026, GAME_PLAN item 8):** the same Render service, with
  `CLUB_CONFIG=club/club.json`, is also a site for the owner's (public) Champaign-
  Urbana club. `windroute/club.py`; `club.json` (hand-edited: name, starts, weight) +
  `club_data.json` (built by `cli club-build` from `club/routes/*.tcx|gpx`, which are
  gitignored, 21 MB). Two parts, both off outside club mode:
  - **Club roads:** every ~20 m grid cell the club's rides pass through. `Candidate.club_frac`
    = share of the in-town riding (within `town_km`, 6.5, of the start) on them; scored as
    `RouteWeights.w_club` (0 on the main site; `club_road_weight` 0.8 in club mode since
    2026-12-18, was 0.5, so leaving and re-entering town on club roads counts for more).
    Owner chose a strong preference over fixed exits so routes can still change things up.
    Plus a small `w_club_country` (0.2) for country riding on club roads: the club's rides
    vouch for good stretches outside town, not only the way out.
  - **Club loops:** the ORS router rarely picks the club's streets itself, so half the
    candidates are the `club loop` shape (`routing._make_club_loop`): ONE ORS call from the
    start through an exit's 4 waypoints, a polygon loop bulging outward from the exit's end,
    and home by the same exit or the next one over. Exits come from `club.find_exits`: rides
    grouped by where they cross 4.5 km out, followed until fewer than half still ride
    together (they spread out, ~4.5-9 km). Exits that leave no room for a loop on a short
    ride are dropped (`routing.club_exits_for_ride`, 70% cap).
  - **Hosting: one Render service serves both sites** (Oct 2026). Render's free tier gives
    750 instance-hours a month per workspace, enough to keep ONE service awake all month
    (with an outside pinger) but not two. `CLUB_HOSTS` (e.g. `routes.illinicycling.org`)
    picks club mode per request by host name (`webapp.current_club()`); club plans use
    `CLUB_ORS_API_KEY` if set (the daily site cap doubles when it is). The club website is
    WordPress.com (Personal plan, which strips iframes), so it links to the subdomain;
    `club.json` `embed_on` still lets illinicycling.org frame it (CSP frame-ancestors; no
    X-Frame-Options on club pages) if they ever embed it.
  - Starts, in this order (owner, 2026-10-20): CBC, LifeCycle (125 1/2 E University Ave),
    Alma (the Alma Mater statue), BikeLab (624 S Fifth St; the shop closed but some still
    start there; it's "Neutral Cycle" in OSM). Only CBC and BikeLab have club rides of their
    own; the others borrow the nearest start's typical exit paths.
  - Look: `club.json` `theme: illini` puts `data-brand="illini"` on <html>; style.css's last
    block uses ONLY official University colors (brand.illinois.edu; web values from
    web.brand.illinois.edu/stylesheet): Illini Blue #13294B surfaces, white text, Illini
    Orange #FF5F05 accents with Illini Blue text on orange; il-blue-30/50/70/80 tints for
    inputs/lines/secondary text; supporting colors only on the map (wind arrows Altgeld /
    Harvest / Arches via `--wind-*`; routes orange, Arches, blue-70, Harvest; others
    Storm-60). Orange text only on full Illini Blue (4.8:1; 3.1:1 on blue-30). No Block I
    (University trademark). Header: club name + "<- Club site" (`website`). Main site
    unchanged (wind.js / start pin read CSS variables with the old colors as fallback).
  - **Club routes** (2026-10-20): the club's own route files are candidates too (shape
    `club route`, `Candidate.label` = cleaned file name, e.g. "St. Joe"; the 15-char TCX
    names are mangled). `club-build` stores them in `club_data.json` `library`: simplified
    to 5 m, elevations, and road names per point from the TCX cue sheet (a cue that names
    no road starts an unnamed stretch, prefixed `cues.UNNAMED`, so it still gets a cue).
    Offered from the start they begin at (within 0.5 km), when within 25% of the distance;
    loops both ways round. No ORS calls; scored on wind/distance/turns/tidiness (no
    busy/poor/surface data; the club vetted them). Until Dec 2026 the best one was always among the
    options ("Club route: <name>"); now they compete on score (see Dec 2026 changes below).
  - `club-build` keeps each exit's settings by matching where it ENDS (within 1 km), since
    exit ids shift when a start is added. Philo Rd exit is off.
    The form shows a start picker instead of the address search; cards show "N% club roads".
  - First live check (Oct 19, SE 4 mph): all 12 candidates came back; top picks 93-100%
    club roads; ordinary loops/rectangles still compete.
  - **Dec 2026 changes (owner: club rides compete, no forced slot):** there's no longer a
    reserved "Club route" pick; the club's own rides win only when they score best. Library
    rides are offered only within the plan's tolerance (floor 5% of the distance, was 25%),
    so a far-off ride no longer stands in for a new route. Club results list the three picks
    plus up to `CLUB_MORE_CANDIDATES` (5) more under "More candidates" (the main site lists
    every route; files are only written for routes that are shown). Tests: `tests/test_club.py`.
- **Waypoint snapping (Oct 2026):** ORS calls send `radiuses` = 350 m for the start, 1.5 km
  for every other waypoint (`routing.START_SNAP_M` / `WAYPOINT_SNAP_M`). Corners in
  section-road farm country can be ~800 m from a road, and ORS's default 350 m dropped those
  candidates with code 2010 (found around Champaign: loops/lollipops were silently failing).
  Waypoints that already snapped are unaffected; previously-lost candidates now come back.
- **Changing-wind scoring (Oct 2026):** routes are scored on the wind you'll MEET, not the
  wind when you leave. `get_wind(..., radius_km=target)` makes ONE multi-location
  Open-Meteo request (start + a ring of 6 points at ~1/3 the ride distance) and attaches a
  `WindField` (hourly, -1..+12 h; space = inverse-distance, time = linear, interpolated as
  u/v vectors so 350°→10° doesn't swing through south). `timed_wind_score` walks each route
  at the rider's still-air pace (`--speed` / web "Average speed", default 17, in the
  distance unit per hour), slowed/sped by the wind: ground speed = pace -
  `WIND_SPEED_EFFECT` (0.25) * headwind, clamped to 0.5-1.6x pace (calibrated to the
  owner's "20 mi out in ~1:15 into it, back in under an hour" = ~18 mph pace in ~10 mph
  wind; milder than constant-power physics because riders push harder into the wind).
  So the clock, and the wind met later, depends on the wind met earlier. It scores `((headwind out - headwind back) - WIND_NET_WEIGHT *
  net headwind) / mean wind met`. In a steady wind a closed loop's net headwind is ~0, so
  this equals the classic `wind_score` (tested); when the wind dies or shifts, the net term
  flips the pick (e.g. tailwind out, calm home). `WIND_NET_WEIGHT = 4` sets the break-even:
  into-wind-first still wins while the wind holds at >= 1/3 of its strength for the ride
  home. Candidates are aimed by `best_aim_bearing` (24 headings probed with a synthetic
  out-and-back; the start-time into-wind bearing wins near-ties, so steady winds seed
  exactly as before). Staging loops start their clock after the transit leg. NWS fallback
  gives a start-point-only (time, no space) field. Cards/CLI now say what the wind does
  ("9 mph headwind out, 7 mph tailwind home") and a note fires when the forecast changes
  >= 5 mph, or turns >= 45° in a >= 8 mph wind, during the ride. `learn.py` still uses the
  classic `wind_score` for past trips (single historical hour).

- **Route names** (2026-12-18, `naming.py`): each route gets a short club-style name
  ("Philo–Tolono Loop") from the farthest place it passes, a second place on loops, and its
  shape. Offline: a bundled GeoNames list (500+ people, CC BY 4.0, credited on /about). A hash
  of the route picks the pattern, so a route keeps its name; the wind can't change it, and an
  out-and-back is never a "Loop". Club routes keep their own names. The name is the card title
  and leads GPX/TCX, Ride with GPS, share, CLI, Discord and MCP names. Tests:
  `tests/test_naming.py`.
- **Phone map** (2026-12-19): the sheet opens on just the compact route cards, and a map
  button hides the panel for a full-screen map (back gesture or the button returns).
- **Map servers down** (2026-12-22): once all four Overpass mirrors have failed within 3 min
  (`surface.servers_down`), a plan waits ~1 s for a cached answer (`planner._lookup`,
  `DOWN_WAIT_S`) instead of up to 10 s. Lookups keep running, and one good answer ends it.
  The terrain check waits 15 s at most (`REGION_WAIT_S`).
- **Scoring speed** (2026-12-22): `scoring._measure` keeps a route's wind, turns, crossings
  and open country on the candidate (`_measured`) and reuses them when the same plan scores it
  again with other weights; `geometry._self_intersections` sweeps along one axis instead of
  comparing every pair. About 4x faster, same scores. A new measurement that depends on
  anything outside `_measure`'s key must be added to the key. Tests:
  `tests/test_measure_reuse.py`, `tests/test_self_crossings.py`.
- **Club Discord command** (2026-12-18). Why: the club wants routes from its starts
  without leaving its Discord. Chosen over a gateway bot (a second always-on process, needs
  message-content access) and a Claude chat bot (API cost): Discord POSTs slash commands to
  `/discord/interactions` on the existing service, checked with PyNaCl against
  `DISCORD_PUBLIC_KEY`. Discord wants an answer in 3 s, so it defers (type 5), plans on a
  2-thread pool, and PATCHes `webhooks/<app>/<token>/messages/@original` (15-minute window,
  no bot token on the host). Club mode only (`webapp.CLUB`, `CLUB_ORS_API_KEY`); links use
  the club host so the share page is club-themed. Times are local in `CLUB_TZ` because
  Render runs in UTC (`tzdata` is a dependency so Windows works too). Ride with GPS
  buttons only when sending has no passphrase (Discord can't ask for one); uploads go to
  the same projects account as the club site until the club's own account is wired in.
  Plans are kept 6 h in memory (a deploy drops them: the button then says "expired").
- **Workout-aware planning + Claude connector** (2026-12-17, merged to `main`).
  Why: the owner uses Claude (claude.ai) as a coach reading Intervals.icu; "plan
  Saturday's ride" should let Claude call the planner, pick a route, and write a
  distance-based workout matched to it, with no manual GPX/TCX step.
  - **Engine (`windroute/workout.py`, via `plan_routes(workout=...)`):** each route is
    re-sampled every 100 m and ridden through the same wind model as the scorer
    (`ground_speed_mph`, wind met over time, exposure). An effort's window starts at a
    point and runs until it has taken `duration_min` at the effort's speed = pace x
    (mid % FTP / 68)^(1/3) (aero power ~ v^3; pace is taken as ~68% FTP). Windows can't
    contain a sharp cue (Left/Right/u-turn from `make_cues`; "slight" and "Continue
    onto" are fine), start after `warmup_min`, end >= 4 km before the finish (3 km
    cooldown + 1), keep order and `min_gap_min`. Picked by DP over efforts (predecessor
    windows are a prefix, so it's one pass each). `prefer`: headwind = mean FELT headwind
    / wind met, and a window needs >= 0.5 mph felt headwind unless the day is calm
    (< 3 mph); climb = grade/3%; flat = 1 - |grade|/2%; any = 0. Town/woods (exposure
    shelter) cost 0.3: the only "stops / town centre" signal we have (documented gap).
  - **Ranking:** a sort key (fits every effort first, then score), not just a weight, so
    "fits beats doesn't" is guaranteed; fitting routes also get `W_EFFORT` (0.6) x mean
    quality. Options are picked among fitting routes; leftover slots get the best
    non-fitting ones headlined "Doesn't fit the workout" with the reason ("only one
    straight headwind stretch of 12+ min"). **No efforts (None or `[]`) = identical
    ranking** (tested).
  - **Intervals text matches the owner's own Dec 3 "Tolono-Pesotum Tempo Pulls" workout**
    (read from Intervals.icu): `Route: ... from <start>. Distance-based steps matched to
    the route...`, a line per effort ("Tempo 1: south on CR 1200E (~km 6) until left onto
    CR 700N."), then `- Warmup 6.5km 63-70%`, `- Tempo <road> 4.9km 78-83% 78rpm`,
    `- Easy via <main road> ..km 60-68%`, `- Endurance Home <road> ..km 65-72%`,
    `- Cooldown 3km 50%`. Boundaries are rounded cumulatively to 0.1 km so the steps add
    up to the route exactly. Road names drop tokens Intervals would parse (`5km`, `20m`,
    `90%`, `3x`) and shorten county roads ("County Road 1200 East" -> "CR 1200E").
    Cadence only when the effort gives `cadence_rpm`.
  - **Course points:** TCX CoursePoints (`Tempo1 go` / `Tempo1 end`: Name is capped at
    10 chars; Notes carry "Tempo 1 start: 12 min 78-83%") merged with the turn cues by
    distance; GPX gets `<wpt>`s. The web app's files carry them too when a workout is
    given (none today: the form has no workout input).
  - **Round 2 from the coaching session (2026-12-18):** warm-up is `warmup_min` long,
    then `- Endurance` until the first effort (merged if < 1 km); the home step is plain
    `- Endurance Home <km>`; a headwind effort with felt headwind < 0.4 x the wind met is a
    **weak** fit (`workout_fit: weak` + note; ranks below strong fits, above non-fits);
    `wind.wind_warnings` flags gusts >= 30 mph / sustained >= 20 mph (plan `wind_warnings`,
    `get_wind` `warnings`). **Overpass outage, not our code:** that day overpass-api.de
    (+ lz4/z) timed out, kumi.systems and private.coffee answered 200 with a
    "runtime error ... osm3s_osm_base" (database offline), maps.mail.ru 504'd our query.
    Every failure is now logged (`windroute.overpass`, once a mirror a minute) so Render's
    log shows which mirror failed and why. If it persists, the options are a self-hosted
    Overpass (costs) or a disk cache that survives restarts.
- **Claude connector (`mcp_server.py` + `asgi.py`, MCP SDK v2.3 `MCPServer`):**
  - Streamable HTTP, stateless + JSON responses, at `/mcp/<MCP_SECRET>`; no route at
    all without a secret of 32+ letters/digits. Host check allows
    `bikeroutegen.onrender.com` + localhost; Origin allows claude.ai / claude.com
    (env `MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS` if claude.ai sends something else:
    the log then says "Invalid Origin header: ..."). OAuth is the later upgrade.
  - Flask is WSGI and the SDK is ASGI, so `asgi.py` (Starlette) owns the server and
    mounts Flask via a2wsgi. One uvicorn worker (rate limits are in memory); no access
    log (the secret is in the path). The SDK's session manager runs once per app, so
    tests build a fresh app per request batch.
  - Tools: `plan_route` (waits up to `MCP_PLAN_WAIT_S` 20 s, else `status: running` +
    `get_plan` poll; plans kept 6 h in memory, 7 days in the store), `start_time` REQUIRED as local wall-clock time at
    the start (Render's clock is UTC, the forecast is local; offsets are dropped, not
    converted). The web form's empty-time "now" has the same UTC issue on Render (the
    form fills in the local time, so it rarely bites). `get_route_file` (writes to static/out,
    served by the existing public `/download/`, 1 h), `send_to_rwgps` (the web button's
    upload, `webapp.send_to_rwgps`), `get_wind` (`wind.hourly_forecast`, shared cache),
    `list_saved_starts` (club.json starts + env `MCP_SAVED_STARTS`: the owner's home is
    deliberately NOT in the public repo). `plan_route` / `send_to_rwgps` share the web
    app's per-IP limiter (key "mcp") and the site-wide ORS cap.
  - **Cold-start lookups (2026-12-18):** the web form prefetches the OSM speed-limit and
    service-road reads when a start is picked; the connector has no form, so `plan_route`
    passes `plan_routes(lookup_wait_s=LOOKUP_WAIT_S)` (12 s) to wait longer for them once
    the routes are ready, and `get_wind` calls `planner.prefetch_area(..., exact=True)`
    since a plan usually follows. An endurance ride with no efforts writes one plain
    `- Endurance ..km 65-72%` step (naming it after one road misled: "Endurance West Baker
    Road 44km").
  - The plan view is built by `webapp.build_results` (extracted from `/plan`; the page
    is unchanged) and the share link by `webapp.share_fragment`, a Python port of
    `share.js encode` (Douglas-Peucker 4 m, deltas, raw deflate, base64url): **keep the
    two in step**. No new public page was added (owner asked to be asked first).
  - Live check (local uvicorn + MCP client, real APIs): CBC, 36 mi, Sat 9 AM, 2x12 tempo,
    SSW 11-12 mph: plan 11 s, 3 of 12 routes fit; top pick 33.4 mi lollipop, both tempos
    heading south into ~12 mph; steps 6.5+4.9+8.9+4.9+25.5+3 = 53.7 km = the route.
  - **Short links (`/s/<id>`):** `webapp.store_short_link` keeps the share fragment in a
    file for 7 days; the connector and the Discord command make them. Render's free disk is wiped on every
    deploy, restart AND 15-minute idle spin-down, so a copy goes to the store (below).
- **MCP round 2** (2026-12-22, merged to `main`). Old calls keep their meaning.
  - **Labels:** steps keep the effort number, hyphenated ("SS 1" -> `SS-1`) so Intervals.icu
    can't read it as a value; course points `SS1 go` / `SS1 end`.
  - **`fit_workout_to_route`** (`existing.py`, `planner.fit_route`): RWGPS link/id, GPX/TCX
    text or an earlier plan + option. No routing calls. Option 0 = as given, 1 = reversed;
    `reverse` says whether turning round is better. Unmeasured fields are null, never 0.
    A GPX has no road names, so corners come from the line's own angles.
  - **`closest_fits`** (`workout.closest_fits`): only when nothing fits; relax `prefer`,
    split an effort, or shorten <= 25%. Each carries the whole workout to resend.
  - **Effort roads:** no effort on a path, trail, service or unnamed way beyond 0.1 km
    (when names are known). Stop signs, lights, rail crossings, rough / unpaved and busy
    road cost quality; the only window is still returned, marked. `road_quality` good / ok /
    poor / unknown + `road_note`. OSM read per ~1 km tile (`surface.hazards_for`, at most
    two reads, cached 7 days in memory). Many rural stop signs aren't in OSM: the note says
    "no stops mapped", never "no stops". Roads choose the place ON a route; between routes
    they only break near-ties (`ROAD_TIE`), because the owner wants wind over roads. **The hazard query has not yet had a successful
    live answer** (every Overpass mirror was down on Dec 22): check it on the first good day.
  - **`duration_min`** instead of `distance`: planned at pace x hours, then up to 4 re-sized
    candidates (`_retime_candidates`) if fewer than 3 routes land within 5%; error beyond 5%
    costs score. Uses the full-route time, not `ride_hours` of a staged loop.
  - **`get_conditions`** (`conditions.py`): its own forecast read, incl. yesterday (ice =
    wet within 12 h before a freezing hour). `best_starts` drops hours already past using
    the forecast's own UTC offset. Rain warns from 0.05 in at any chance, and the amount
    costs score. Starts that score 0 or run into the dark are left out (`allow_dark`);
    an empty list comes with a `note`.
  - **`cafe_stop`** (`cafes.py`): one small Overpass read for the area; routes with a cafe
    come first, but never ahead of one that fits the workout; one ORS call per shown option
    to detour <= 1.6 km (<= 5 km added). `_ors_directions(keep_spurs=True)` there: the usual
    clean-up cuts an in-and-out, which is what a cafe stop is. Picked 45-75% of the way
    round (or near `near_mi`), 30+ min before closing when the hours can be read
    (`hours.py`), on or within 300 m of the line if possible. After a detour a timed route
    is made again smaller (at most `CAFE_CALLS` 8 ORS calls a plan; ORS allows 30 a minute);
    if that fails the route is left alone and `Stop.visit_km` says what going would add.
  - **Late road lookups:** what isn't back in time is in `PlanResult.missing`;
    `finish_lookups` retries it for ~8 min in the background (cached, stored), and the
    connector puts it in the plan (`apply_late`; `road_checks` = loaded / loading /
    loaded_late / failed). Routes, order and effort places never change after the answer.
    On Render the saved starts' areas are preloaded at startup (`preload_starts`).
  - **Speed limits are read in 0.2 degree tiles** (`surface._fast_from_tiles`, Dec 22). The
    whole-area query declares 32 MB (more gets refused on busy days) and dense areas such as
    Mokena need more: "Query ran out of memory" every time. That answer was also counted
    against the one healthy mirror, so retries went to the dead ones first. Now: two tiles
    at a time, each cached and stored; retries ask only for missing tiles the routes pass
    through; a tile that's too big is read in quarters; `OverpassTooBig` never marks a
    mirror sick; two failures with nothing read ends the try.
  - **Routing calls (Dec 22):** OpenRouteService allows 30 a minute (measured). Two plans at once went
    over it and a refused route was dropped silently (it cost a live test its best route).
    `routing._wait_for_ors_turn` spaces calls (28/min per key), a 429 holds all calls while one
    at a time tests whether it's over (none waits past 60 s into its plan), identical calls share one answer for an hour, and what's still lost is logged
    and put in the plan's notes ("routes: ...").
  - **Light wind and mazes (Dec 22, owner's request):** `scoring.for_light_wind` halves the
    wind weight, doubles turns and raises busy roads 1.5x at a mean of 6 mph or less, fading
    out by 9; wind never drops to nothing. Over 1.5 turns a mile costs up to 0.8 of score
    (`planner._charge_twisty`), only when a simpler route meets the same limits; such a
    route is also the last choice as an alternative.
  - **Overpass logs:** "OUTAGE" = no mirror answered; "BUG in the query" = HTTP 400.
    The test suite now refuses real network connections (`conftest.py`).
  - **Store (`windroute/store.py`):** Upstash Redis (owner's pick), REST over `requests`,
    on only with `UPSTASH_REDIS_REST_URL` + `UPSTASH_REDIS_REST_TOKEN`. Nothing in it raises;
    after a failure it's left alone for 60 s and everything works as without it. JSON only,
    never pickle. Writes happen in the background. Keys (`brg1:`): `plan:` and `link:` 7 days;
    `svc:` / `haz:` tile blocks, `fast2:` speed-limit tiles 14 days; `cafes2:` 7 days;
    `route:<rwgps id>` + the `routes` list (newest 200, 2 years). Upstash deletes a free
    database after ~30 idle days, so `check_in` writes one key a day while the app runs.
    `/s/` ids can be guessed at, so store lookups there share one site-wide rate limit.
  - **Plan records:** a finished plan becomes plain data (`mcp_server._record`: summary +
    per option the route, GPX, TCX, names, workout text with a link slot). get_plan,
    get_route_file, send_to_rwgps and fit_workout_to_route all read that, whether the plan
    is in memory or from the store. A plan still RUNNING when a deploy hits is lost.
  - **Route memory:** only routes sent by the connector's `send_to_rwgps` (not the website's
    button, which anyone can use). `list_past_routes`; `fit_workout_to_route(past_route=)`;
    `plan_route(avoid_recent=N)` costs at most 0.15 of score, so wind still decides.

---

## Key decisions & gotchas (the non-obvious stuff — read before changing these)

- **`generate_candidates` runs the candidate ORS calls CONCURRENTLY** (bounded
  `ThreadPoolExecutor`, `engine.ORS_MAX_WORKERS=6`; CODE_HEALTH Task A2). Per-shape
  seed indices are assigned before dispatch and results are slotted back into plan
  order, so the result set + tie-break ordering match the old serial path exactly —
  only latency changed. `workers=1` = serial (debugging). The per-call 429 back-off
  in `_ors_directions` still applies; the old `sleep` arg is now a no-op. Keep new
  per-candidate builders thread-safe (no shared mutable state) if you add shapes.
- **ORS `profile_params.weightings.quiet` is a NO-OP on the public API** (accepted,
  silently ignored — verified byte-identical routes). All "quiet" steering is done via
  the scoring penalty, never at the routing level.
- **`cycling-road` hard-avoids paths AND on-road bike lanes.** That's why road rides use
  `cycling-regular`. Don't switch it back.
- **ORS `paved_frac + unpaved_frac` does NOT sum to 1** — untagged surface is counted as
  neither (defaults to paved upstream). So we display confirmed-gravel %, not paved %.
- **ORS often reports ~0% gravel where gravel really exists** (e.g. Champaign township
  roads). `--surface-source osm` + the correction cache are how real gravel gets in.
- **Zone detector calibration:** farmland is the DOMINANT signal (`W_FARM=1.0`); quiet
  road-km is only a minor tiebreaker (`W_GRID=0.15`) because a dense road grid correlates
  with SUBURBIA (more km) — rewarding it heavily picks the wrong direction. `W_ART=0.4`.
  Two None-gates: relative standout test (`min_advantage`) + "already in good country"
  (home inner-ring farmland density ≥ 70% of best sector → no staging). Verified:
  a suburban start → a quiet zone ~12km out; an already-rural start → None.
- **Geometric loop sizing:** `_polygon_loop_waypoints` builds a regular n-gon whose
  circumscribing circle is offset one radius along `bearing` so the START sits on the
  circle and the loop bulges toward `bearing` (aim into wind). Radius solved so crow
  perimeter × `detour` (1.25) ≈ target. `_LOOP_SIDES` cycles 5/4/6 and orientation
  flips by seed for variety. Convex ⇒ no self-crossings by construction. The vertices
  are crow points ORS snaps to the grid (works in practice, like the rectangle); a bad
  seed that 404s is just skipped in `generate_candidates` (it catches `HTTPError`).
- **Staging avoids the off-road centroid:** the zone center is a farmland CENTROID that
  often sits mid-field — routing a leg TO it 404s (ORS code 2010 "no routable point").
  So `_make_staging` NEVER targets it: the stem aims at a crow point a loop-radius SHORT
  of the centroid, and the geometric loop (anchored at the stem's real routed end,
  bulging toward the zone) centers itself ON the centroid using only routable ring
  waypoints. (Was previously: build a `round_trip` loop first and aim the stem at
  `l_coords[0]`; round_trip is retired from staging.)
- **`_strip_backtracks` runs PER ORS LEG, never on assembled geometry:** a deliberate
  out-and-back / lollipop-stem retrace (out leg + reversed out leg) looks exactly like
  one giant backtrack, so cleaning the *assembled* route would collapse the whole
  return. It lives inside `_ors_directions` (after `_waytype_run_km`, which needs the raw
  positional indices), and keeps `eles` aligned.
- **Staging distance cap:** `_resolve_ride_area` rejects a zone whose crow transit >
  0.3·target (so 2·transit ≤ 0.6·target) — a 20mi ride won't try to stage 12km away;
  staging needs a bigger `-d`.
- **`Candidate.score_coords`:** wind is scored on `score_coords or coords`. Staging sets
  it to the loop only, so fixed transit legs don't pollute the wind line. Default None.
- **`generate_candidates(... zone=...)`:** only emits the `staging` shape when a zone is
  passed; strips it otherwise.
- **Nominatim can't reliably geocode named TRAILS or "&" intersections** — tell the user
  to use a street address or drop a pin for `lat,lng` at a trailhead.
- **Web autocomplete uses Esri, then Photon, NOT Nominatim:** Nominatim's policy forbids
  per-keystroke autocomplete; Esri (first, since Dec 2026) and Photon (komoot) are built for
  it (Open-Meteo is a town-only fallback). The browser now calls Esri and Photon directly
  (both send CORS headers; each host is in CSP `connect-src`); the rest below still holds
  for the server-side `/suggest` path.
  `/suggest` is a **same-origin proxy** because the page CSP is `default-src 'self'` — a
  browser fetch straight to a geocoder would be blocked, and the proxy also lets us send a
  proper User-Agent. `suggest_places` over-fetches and re-ranks **prefix-then-population**
  so a populous prefix match outranks a tiny exact-name village the user didn't mean.
- **CSP posture:** `script-src 'self'` (the one inline `<script>` was moved to
  `static/app.js`), but `style-src` keeps `'unsafe-inline'` because the templates use inline
  `style="…"` attributes throughout — tightening it would mean stripping all of those.
- **Picked-suggestion precision:** selecting an autocomplete item posts hidden
  `picked_lat/lng/label`; if the visible text still equals the label, webapp routes from the
  exact coords and passes `location_label` so results show the address (not raw coords).
  Editing the text after picking clears the coords. The JS coordinate-skip matches a lat,lng
  *pair* so house-number addresses ("123 Main St") still autocomplete. `datetime-local`
  posts `YYYY-MM-DDTHH:MM` (parsed by `dateutil`); empty/absent → webapp uses `"now"`.
- **A virtualenv is NOT relocatable:** `pyvenv.cfg` + `Scripts/` hardcode the creating
  Python's absolute path. `.venv/` is gitignored, but the project lives in OneDrive, which
  synced machine-A's venv onto machine B where it couldn't run. `run.bat` self-heals (runs
  `python --version`, rebuilds on failure). Never commit or sync a venv.
- **Privacy:** all in-repo examples use Chicago / a landmark address / generic IL towns — the
  owner's home town + street address were scrubbed from README, CLI help, docstrings,
  comments, and this file. **Current files only**; git history still contains them and the
  owner is OK with that ("just don't want it obvious").
- **RWGPS API quirks** (`rwgps.py`): auth is api_key + auth_token **headers**
  (`x-rwgps-api-key` / `x-rwgps-auth-token`), no password — the token is minted from the
  API client's edit page. Trips are `/trips.json` (the `users/{id}/trips.json` form 404s).
  **Pagination meta is nested under `meta.pagination`** (`page_count`, `next_page_url`) —
  reading it at top level silently stops after page 1. Track points use legacy compact
  keys (`y`=lat, `x`=lng, `e`=elev) — parsed defensively. `departed_at` is **tz-aware**;
  `get_wind_historical` strips it to naive local (Open-Meteo `timezone=auto` is naive) or
  subtraction with `datetime.now()` raises.
  **Route upload** (`POST /routes.json`) is multipart only and async: 202 + a task, poll
  `/tasks/{id}.json` until `completed`, the route id is in `items[].item_id`. Visibility
  can't be set on upload (account default); `PUT /routes/{id}.json` can change it later.
- **`learn` is slow at scale:** one Overpass + one historical-wind call per trip (~0.5s+
  paced). Use `learn --no-surface` for a fast geometry/distance/direction pass; full `learn`
  for surface/path-run/lane/wind. Shape comes from RWGPS `track_type` (not the computed
  `_self_overlap`, which is a fallback). Trips cache in `~/.windroute/trips/`.
- **Windows console is cp1252:** `cli.py` reconfigures stdout to UTF-8 at import or rich's
  box-drawing/maths glyphs (`█ ≤ ⚠`) raise `UnicodeEncodeError`. Don't remove that.
- **Region classifier — relief is range/std, NOT `_smoothed_ascent`:** the work plan suggested
  reusing `_smoothed_ascent`, but that measures ascent *along an ordered route*. Region-level
  relief is elevation **spread over a sampled grid** (range + std), fetched from Open-Meteo's
  keyless `/v1/elevation` endpoint (up to 100 pts/call; we send a ≤25-pt disc grid). Mountain
  detection keys off `relief_std_m` / `relief_range_m`; if the elevation fetch fails those are
  `None` and the classifier simply can't pick `mountain` (no crash).
- **Archetype tuning is regression-safe by construction:** the `grid-farmland` `RouteWeights`/
  `ZoneWeights` rows are built FROM the existing module constants (not re-typed numbers), so they
  can't drift, and `weights_for(None) is weights_for("grid-farmland")` (identity). `evaluate` and
  `find_ride_zone` reduce to the exact prior arithmetic when archetype is None/grid-farmland —
  e.g. zone `land`/`land_in` = `w_farm*farm` only (forest/water weights 0), so the "already in good
  country" density ratio is unchanged. **Zone centroid weights are kept SEPARATE from score weights**
  (`FARM_CENTROID_W=1.0` ≠ `W_FARM=1.0` conceptually; grid centroid `0.1` ≠ score `0.15`) — reusing
  score weights for the centroid would silently move the grid-farmland zone center and break
  byte-identity. New forest/water centroid weights are 0 for grid-farmland.
- **Region classifier Overpass query gotcha:** the union MUST be `(...);out geom;` — a missing
  `;` after the `)` is a silent **400 Bad Request** (cost me a debug cycle). The query is heavy
  (roads + all land-use/natural at 10 km), so `overpass-api.de` frequently **504s** under load;
  the classifier then returns `unknown` (low confidence) by design. **Mitigated in Task 5:** all
  Overpass reads now go through `surface.overpass_json`, which falls back across `OVERPASS_MIRRORS`
  (overpass-api.de -> maps.mail.ru -> kumi.systems), so a 504 on the primary no longer kills a read.

- **OSM tiles need a `Referer`:** the web app once sent `Referrer-Policy: no-referrer`, and
  tile.openstreetmap.org answered every tile with a redirect to its "Blocked tiles" page.
  Keep `strict-origin-when-cross-origin` (sends only the origin, never route params) and use
  `tile.openstreetmap.org` (the `{s}.` a/b/c subdomains are deprecated). The CSP `img-src`
  must list every tile host (OSM, `*.tile-cyclosm.openstreetmap.fr`, `*.tile.opentopomap.org`).
- **ORS moved hosts (Oct 2026):** the API is now `api.heigit.org/openrouteservice/v2/...`
  (`routing.ORS_URL`). The old `api.openrouteservice.org` answers 403 `"Quota exceeded"`
  even when the dashboard shows full quota — so if that error shows up with quota left,
  suspect another URL change before blaming usage. The dashboard is still at
  openrouteservice.org/dev.
- **CARTO basemaps now need an API key** — their keyless tiles come back stamped
  "API KEY REQUIRED" with HTTP 200, so tile-error fallbacks never fire. Don't reintroduce.
- **The ride/wind model exists twice:** `wind.js` ports `WindField` lookup and
  `ground_speed_mph` (`WIND_SPEED_EFFECT` 0.25, clamps 0.5-1.6x) from Python so the map's
  per-section wind arrows match what the scorer assumed. Change one, change both.
- **`from windroute import geocode` is the function, not the module** (the package
  re-exports `geocode()`); tests that monkeypatch the module use
  `sys.modules["windroute.geocode"]`.

## What the trip history revealed (Jun 2026, newest 200 trips → 108 outdoor rides)

The owner's *better-era* rides (he asked for the newest 200, not all 604 — older ones predate
his improved route-making). Every tuning decision below is backed by this:
- **Typical ride ~22 mi** (middle half 10–33). **82% loops** (89/108), few out-and-backs →
  loop-first default validated.
- **Avoids gravel** (mean 3%, median 0%) and **busy highways** (mean 0%) → gravel penalty and
  `W_BUSY=1.5` justified, unchanged.
- **Paths are connectors:** median 38% total path but only 15% longest contiguous run → the
  run-based `W_PATH` (free band 0.25) leaves his normal rides untouched; only the minority with
  long stretches (run p90 49%) get hit. This is *why* the path model was redesigned.
- **Seeks bike lanes** (mean 24%, p90 53%) → `W_BIKELANE` 0.4→0.6 (could go higher).
- **Wind premise holds:** 64% of rides go into the wind first (mean score +0.52, ~61° off the
  headwind line) → `w_wind=1.0` supported.
- **Direction:** a strong, consistent directional lean (one dominant sector, then two
  adjacent ones) — confirms the "ride out toward the open farmland" preference and
  motivates the preferred-direction bias (next steps).

## Possible next steps (discussed, NOT built)

- ~~Wind-exposure weighting~~ **BUILT 2026-12-17**, see "Wind exposure" above.
- **BUILT 2026-12-21** (see "Open country" above): ~~Transit-to-good-roads (suburban
  escape) by default~~
- **Preferred-direction / force-a-path vs wind** (data-backed — the owner has one dominant
  heading): **directional ride-area *staging* is now built** (`--ride-area <direction>`), but
  it only biases staging. Still open: (a) a direction/path bias for **normal (non-staging)
  rides**, where the optimizer still aims into the wind first (owner often wants to ride a
  particular local trail/road out regardless); (b) a "best-day finder" scanning the 7-day
  forecast for the day that best rewards a chosen-direction ride (`get_conditions` now ranks
  start times over 7 days, but not for a direction). The `learn` direction
  histogram could seed a default bias.
- ~~Default the start box to the most recent start~~ **BUILT 2026-12-17**: `app.js` fills a
  fresh form (`data-fresh`, set by `/` without `?edit`) from localStorage `windroute:last-
  start` (saved by `map.js` from your OWN results pages only, now with the label) or the
  newest recent start; map.js then centres on it with the pin.
- **Tune `WIND_SPEED_EFFECT` from ride history:** RWGPS trips have per-ride speed and `learn`
  already backfills historical wind, so the headwind slowdown (hand-set to 0.25 from one
  anecdote) could be fitted to real rides.
- **Auto-tune weights from `learn`:** the analysis already emits suggested weight changes;
  a future pass could fit the weights to the trip history instead of hand-tuning. (Deliberately
  deferred — owner chose "analysis + review" over auto-retune.)
- **Strava-heatmap screenshot parsing** (owner idea, explicitly "later"): no Strava API
  access, but could screenshot a local heatmap to parse as a popularity/scenery signal.
- **More surface sources:** Indiana DOT `LRSE_Surface_Type` ArcGIS (clean template);
  county road-commission GIS for local gravel data (Michigan's open layer lacks surface).
- **Watch the staging value-add on a cross-wind (E/W) day** — logically sound but never
  yet seen winning live (test days had SW wind, which already favors riding south).
- **Smarter route optimization (algorithm)** — prompted by a "use weighted graph
  optimization / AI to make the map" suggestion. Assessment: ORS *already* does weighted
  graph optimization (A*/CH on the OSM graph) per leg, and "AI to create the map" is a
  non-starter (OSM is ground truth; a generative map would hallucinate roads). The real
  reason it's generate-and-score, not one clever Dijkstra: the objective is **non-additive /
  global** — "headwind while fresh, tailwind home" depends on which half of the loop an edge
  is in, plus target-length + longest-contiguous-path + self-crossings are whole-route
  properties. That makes it an **orienteering-class (NP-hard) problem**; komoot/ORS
  `round_trip` are all heuristics too. Realistic improvements, best bang-for-buck first:
  (1) **deterministic local-search/2-opt refinement** on existing candidates — edge swaps on
  the real graph to raise wind score while holding length; fits the current architecture, no
  new infra (offered to prototype, deferred). (2) **wind-biased edge weights** for the
  outbound leg (cost lowered for edges pointing into the headwind), route out to a turnaround
  then home on different roads — needs a router we control (self-hosted ORS/Valhalla/
  GraphHopper; public ORS exposes no per-edge custom weights, and its `quiet` weighting is a
  no-op). (3) full metaheuristic (SA/genetic/ant-colony) — most principled, biggest build,
  still heuristic on the length constraint, uncertain payoff.

# windroute (BikeRouteGen)

**Wind-smart cycling routes.** Give it a start, a distance, when you're riding and your
pace; it pulls the hourly wind forecast for the hours you'll be out and returns a
**recommended route plus two alternatives**, planned so you head **out into the wind
while fresh and ride the tailwind home**. If the wind is forecast to die or swing round
mid-ride, it plans for the wind you'll *meet*, not just the wind when you leave.

It's used four ways, all running the same planner (`windroute.planner`):

| | What it is | Where |
|---|---|---|
| **Web app** | Full-screen map + side panel: plan, compare, download GPX, share, send to Ride with GPS | Hosted on Render: <https://bikeroutegen.onrender.com> |
| **Claude connector** | MCP tools so Claude (e.g. as a coach reading Intervals.icu) can plan a ride, fit a workout's efforts onto it and write the matching workout | `/mcp/<MCP_SECRET>` on the same service |
| **Club mode** | The same site for a cycling club: pick a club start, routes favor the club's roads out of town | Same service, on the club's hostname |
| **Club Discord command** | `/route distance:50 start:CBC when:Sat 8am` in the club's Discord: club-mode picks with map links and Send to Ride with GPS buttons | `/discord/interactions` on the same service |

There's also a **command line** (`python -m windroute.cli`) for planning from a terminal,
teaching it roads you know, importing your Ride with GPS history and building club data.

---

## How it plans a ride

1. **Finds your start** — a town, a street address, `lat,lng`, Google-Maps DMS
   (`41°31'36.3"N 87°52'18.0"W`), a pin on the map, or a saved start. House numbers come
   from Esri first, then OpenStreetMap and the US Census geocoder.
2. **Pulls the wind** — hourly forecast for the ride window at your start and a ring of
   points around it (Open-Meteo; US National Weather Service as a fallback).
3. **Generates candidates** of your distance (OpenRouteService) in several shapes —
   loop, lollipop, wind-aligned rectangle, optional out-and-back — aimed at the heading
   the forecast favors.
4. **Rides each one at your pace** (a little slower into headwinds, faster with tailwinds)
   and scores it on:
   - the wind it meets, **weighted by shelter** — a headwind through town or trees counts
     for less than one across open fields (10 m land-cover map);
   - surface (avoid gravel on road rides, seek it on gravel rides), busy roads, parking
     lots and service roads, bike lanes, multiuse paths (good as connectors, not as the
     ride), turns, tidiness and distance.

   A better wind line beats better roads: open country and quiet roads settle close calls.
   In light wind (about 6 mph or less) wind counts half, and simple, quiet routes count more.
5. **Returns three picks**, each leading on a different benefit (stronger wind line,
   quieter roads, more bike lane, closer distance) and a genuinely different ride. Each gets a short
   name from the places it passes ("Philo–Tolono Loop").
6. Optionally **fits a workout** onto the route — each effort on a straight stretch long
   enough to hold it, into the headwind by default — and writes a distance-based
   Intervals.icu workout to match.
7. Optionally **stages** the ride to quieter country (`ride area`): transit out, loop on
   the wind there, ride home.

---

## Using the web app

**Planning**

- **Start** — type a town or address; suggestions come up as you type (recent starts
  first, then Esri, with Photon as a backup) and the best match fills in inline. If no
  source knows your house number, pick the street and click your house on the map — that
  pin keeps the address and is saved to your recent starts. You can also click the map
  or use "my location". The form opens on this browser's last start.
- **When** — defaults to the next quarter hour, with quick picks (Now, In 1 hr,
  Tomorrow 7 AM, the weekend morning). A line under it reads the plan back: when you'll
  be back, and sunrise/sunset with a lights reminder if you'll ride in the dark.
- **Distance**, **pace** (still-air speed, default 17 mph) and **ride type**. *Advanced*
  adds shapes, surface source, ride-area staging, tolerance, candidate count and terrain
  tuning.

A plan takes ~10–40 s.

**Results**

- The three picks are drawn in distinct colors (**All routes** shows the rest). Select one
  by its card, on the map, with ↑/↓ or by swiping on a phone: the map zooms to it, chevrons
  show the direction, and its **elevation profile** appears.
- **Wind along your route** — an arrow about every 2 miles shows the wind *when you get
  there*: red headwind, amber crosswind, green tailwind (also as a strip under the
  elevation profile). Toggle with **Wind**.
- **Map styles** — *Map*, *Cycling* ([CyclOSM](https://www.cyclosm.org)) and *Topo*
  (OpenTopoMap). Click anywhere for a Street View link. On a phone, a button on the map
  hides the panel and gives the map the whole screen.
- **Download GPX**, **Send to Ride with GPS** (when the host has it set up), **Edit plan**
  (back to the form, inputs kept) and **Share**.

**Share links** carry the routes *inside the link* (simplified, compressed, after the `#`),
so nothing is stored on the server and links never expire. Expect ~5,000 characters for
three routes — fine for messaging apps, maybe not SMS. (The Claude connector and the Discord
command hand out short `/s/…` links instead; those are stored for up to 7 days.) A shared
link shows where the ride starts.

The **About** page covers privacy (no accounts, cookies or tracking; what's sent to which
service), the ride-safety disclaimer and the data credits.

---

## Use with Claude

BikeRouteGen is a **custom connector** in claude.ai, so Claude can plan the ride, place
the workout's efforts on it and write a matching distance-based workout to your calendar.

**Set up:** on Render, set `MCP_SECRET` (see [Hosting](#hosting-on-render)). Then in
claude.ai: Settings → Connectors → **Add custom connector**, URL
`https://bikeroutegen.onrender.com/mcp/<MCP_SECRET>`, no authentication. Anyone with that
URL can plan on your ORS key (still under the site's rate limit and daily cap), so treat
it like a password; change `MCP_SECRET` to revoke it.

| Tool | What it does |
|---|---|
| `plan_route` | start (saved start name, address or `lat,lng`), distance + unit **or** `duration_min`, **local** start time (required: the server runs in UTC), pace, ride type, optional shapes / ride area / direction / `workout` / `cafe_stop` / `avoid_recent` / `max_path_pct`. Returns a `plan_id` and, per route: distance, climb, time, wind summary and headwind/tailwind share, road notes, `path_pct`, effort placements, the Intervals.icu workout text and a share link. Past ~20 s it answers `status: running`. |
| `fit_workout_to_route` | fits a `workout` to a route you already have: a Ride with GPS link, GPX/TCX text, or an earlier plan's option. Also checks it in reverse. |
| `get_plan` | the result of a running or recent plan (kept 7 days with storage set up, else 6 h or until a restart). Road checks that were slow (`road_checks: loading`) are filled in here once OpenStreetMap answers. |
| `get_route_file` | GPX or TCX download link (1 h) with course points at every effort's start and end. |
| `send_to_rwgps` | uploads the route (TCX, turn cues + effort points) and returns its Ride with GPS URL. |
| `get_wind` | hourly wind (speed, gusts, direction) at a point or saved start — indoor or outdoor? Also warms the plan's lookups. |
| `get_conditions` | hourly temperature, feels-like, rain, wind and gusts, sunrise/sunset, warnings; with `ride_min`, up to 5 good daylight start times over up to 7 days, with rain amount (`allow_dark` includes the dark ones). |
| `list_past_routes` | routes this connector sent to Ride with GPS (needs the storage below); replan one with `fit_workout_to_route`. |
| `list_saved_starts` | the club starts plus `MCP_SAVED_STARTS`. |

A `workout` (`prefer`: `headwind` (default), `any`, `climb`, `flat`; `efforts: []` is an
endurance ride and leaves the ranking unchanged):

```json
{"efforts": [
   {"label": "Tempo 1", "duration_min": 12, "target_pct_ftp": [78, 83], "prefer": "headwind", "cadence_rpm": 78},
   {"label": "Tempo 2", "duration_min": 12, "target_pct_ftp": [78, 83], "prefer": "headwind", "cadence_rpm": 78}],
 "warmup_min": 15, "min_gap_min": 8, "ftp_w": 221}
```

Each effort goes on a straight stretch (no real turns) long enough to hold it at the
effort's speed in that wind, after the warm-up, in order, with the gap between. Routes
that fit every effort rank first; the rest say why ("only one straight headwind stretch
of 12+ min").

**Example**

> **You:** Plan Saturday's ride.
>
> **Claude:** *(reads Saturday from Intervals.icu: 2x12 min tempo, ~2 h; calls `plan_route`
> from "CBC", 36 mi, 2026-12-19T09:00, with the workout)* Top pick is a 33 mi lollipop:
> Tempo 1 south on CR 1200E from km 6.5 into an 11.6 mph headwind, Tempo 2 south on
> CR 1500E from km 20, tailwind home. Want it on your calendar and in Ride with GPS?
>
> **You:** Yes.
>
> **Claude:** *(calls `send_to_rwgps`, writes the workout to Saturday)* Done — steps:
> `Warmup 6.5km 63-70%` / `Tempo CR 1200E 4.9km 78-83% 78rpm` / `Easy via CR 600N 8.9km
> 60-68%` / `Tempo CR 1500E 4.9km 78-83% 78rpm` / `Endurance Home CR 1200E 25.5km
> 65-72%` / `Cooldown 3km 50%`

---

## Hosting (on Render)

The live site is a Render **Web Service** deployed from `main` (pushing to `main`
redeploys it).

- **Build command:** `pip install -r requirements.txt`
- **Start command** (the dashboard's wins over the `Procfile`):
  `uvicorn asgi:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*" --no-access-log --workers 1`

`asgi.py` serves the Flask site plus, when `MCP_SECRET` is set, the Claude connector. Keep
`--workers 1` (rate limits and plan jobs live in memory) and `--no-access-log` (the
connector's secret is in its URL). Point an uptime pinger at `/healthz` (answers `ok`
without doing any work) so the free instance doesn't sleep.

**Environment**

| Variable | Needed for | Notes |
|---|---|---|
| `ORS_API_KEY` | everything | OpenRouteService key (free: [signup](https://openrouteservice.org/dev/#/signup), 2,000 routes/day; a plan uses ~12–15). |
| `ESRI_API_KEY` | address search (optional) | ArcGIS Location Platform key. It's sent to the browser for type-ahead, so restrict it by referrer. Without it Esri still answers today; the other geocoders are the fallback. |
| `RWGPS_API_KEY`, `RWGPS_AUTH_TOKEN` | Send to Ride with GPS (optional) | Routes go into *that* account and are made public — a separate account works well. |
| `RWGPS_SEND_PASSPHRASE` | (optional) | Makes the send button ask for a passphrase. Recommended on a public site: without it any visitor can add public routes to that account. |
| `MCP_SECRET` | Claude connector | 32+ random characters: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `MCP_SAVED_STARTS` | (optional) | Your own starts, kept out of the public repo: `[{"name": "Home", "lat": 41.88, "lng": -87.63}]` |
| `PUBLIC_URL` | (optional) | Base for connector links; default `https://bikeroutegen.onrender.com`. |
| `MCP_ALLOWED_HOSTS`, `MCP_ALLOWED_ORIGINS`, `MCP_PLAN_WAIT_S` | (optional) | Connector host/origin allow-lists and how long `plan_route` waits (default 20 s). |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | plans, `/s/` links and map lookups that survive a deploy; past routes (optional) | A free [Upstash](https://upstash.com) Redis database: copy both from its REST API section. Without them everything still works, but is forgotten on a restart. |
| `RATE_LIMIT_PLANS`, `SITE_ORS_PER_DAY` | (optional) | Plans per IP per 5 min (default 30); site-wide daily ORS cap (default 1800). |
| `CLUB_CONFIG`, `CLUB_HOSTS`, `CLUB_ORS_API_KEY` | club mode | See [Club mode](#club-mode). |
| `MAIN_SITE_URL` | (optional) | Where the club site's "Full planner" button goes; default `PUBLIC_URL`. |
| `DISCORD_APP_ID`, `DISCORD_PUBLIC_KEY`, `CLUB_PUBLIC_URL`, `CLUB_TZ`, `DISCORD_PLANS_PER_USER` | Discord command | See [Club Discord command](#club-discord-command-route). |
| `SHORT_LINK_DIR` | (optional) | Folder for the short links' local copies; default `data/shares`. |

The public site ships with security headers (CSP, `X-Frame-Options`, HSTS), server-side
input limits, the rate limits above, and the `/about` page — all on by default.

> **Never commit an API key** — the repo is public. Keep keys in the host's secret env
> vars only.

### Club mode

Riders pick one of the club's starts instead of typing an address, results list the
three picks plus up to 5 more routes (`CLUB_MORE_CANDIDATES` in `webapp.py`), and routes
strongly prefer the roads the club already rides in and out of town (club rides compete
on score and stay near the asked distance).

1. Put the club's rides (GPX/TCX) in `club/routes/` (kept out of git) and edit
   `club/club.json`: name, starts (`lat`/`lng`), `club_road_weight`, `embed_on` (sites
   allowed to embed the planner).
2. `python -m windroute.cli club-build` writes `club/club_data.json` and prints the exits
   it found; set an exit's `enabled` or `home_only` there, and re-run after adding rides.
3. Set `CLUB_CONFIG=club/club.json`, plus `CLUB_HOSTS=routes.yourclub.org` to serve the
   club site only on that hostname (CNAME it to the host; everywhere else stays the normal
   site), and optionally `CLUB_ORS_API_KEY` for the club's own routing quota.

### Club Discord command (`/route`)

`discord_bot.py` answers Discord's slash-command requests on the same service (no bot
program, no extra Render service). Someone types `/route distance:50 start:CBC when:Sat 8am`
(`type`, `pace` and `unit` are optional too); the bot says it's thinking, plans in club mode
with the club's key, then edits its message into the three picks: distance, climb, time, wind,
a map link each (the club-themed share page, kept 7 days) and, when Ride with GPS sending is
set up without a passphrase, a "Send N to Ride with GPS" button each. Times are read in
`CLUB_TZ` (default `America/Chicago`); with no `when` it's the next hour, or 8 AM the next
morning when that would be before 6 AM or after 7 PM. Limits: 4 plans per person per 10 minutes
(`DISCORD_PLANS_PER_USER`), plus the site's own rate limit and daily ORS cap.

1. <https://discord.com/developers/applications> > **New Application** (e.g. "Illini Cycling
   Routes"). From **General Information** copy the **Application ID** and **Public Key**.
2. On Render set `DISCORD_APP_ID` and `DISCORD_PUBLIC_KEY` (and `CLUB_PUBLIC_URL` if the
   map links should use another address than the first `CLUB_HOSTS` name). Deploy.
3. Back in **General Information**, set **Interactions Endpoint URL** to
   `https://bikeroutegen.onrender.com/discord/interactions` and save (Discord sends a signed
   test ping; saving fails if the service isn't answering).
4. **Installation** (or OAuth2 > URL Generator): scopes `applications.commands` (+ `bot`,
   no permissions needed), open the link and add it to the club's server.
5. **Bot** > Reset Token, then locally (the token stays on your computer, never on Render):

   ```powershell
   $env:DISCORD_APP_ID="..."; $env:DISCORD_BOT_TOKEN="..."; $env:DISCORD_GUILD_ID="<server id>"
   python scripts/register_discord_commands.py
   ```

   With `DISCORD_GUILD_ID` the command appears in that server at once; without it it's
   global. Run it again after changing the club's starts or the command's options.

---

## Running it locally

You need [Python](https://www.python.org/downloads/) 3.11 or newer and an ORS key.

```powershell
[Environment]::SetEnvironmentVariable("ORS_API_KEY", "PASTE_YOUR_KEY_HERE", "User")
```

(Open a new terminal afterwards so it picks the key up.)

**Web app:** double-click **`run.bat`**. It builds `.venv` the first time (or rebuilds it
if it was copied from another machine), starts the site on `http://127.0.0.1:5000` (local
only) and opens your browser. Close its window to stop it. This runs the Flask site
without the connector; `uvicorn asgi:app --port 5000` runs both.

**Command line / development:**

```powershell
cd path\to\BikeRouteGen
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

### Command line

```powershell
python -m windroute.cli plan -l "Chicago, IL" -d 30 -s "2026-06-14 08:00" -r road
```

It prints a ranked table and writes three routes, each as a `.png` map + `.gpx`, auto-named
from the ride (e.g. `jun14-30mi-loop-Swind.gpx`; `-o myride` forces `myride.*`,
`myride-alt1.*`, `myride-alt2.*`).

| `plan` option | Meaning |
| --- | --- |
| `-l, --location` | Town, street address, or `lat,lng` / DMS. |
| `-d, --distance`, `--unit` | Total distance; `mi` (default) or `km`. |
| `--duration` | Ride time in minutes, instead of `--distance`. |
| `-t, --tolerance` | Free ± distance buffer before it's penalized (default 3). |
| `-s, --start` | `"YYYY-MM-DD HH:MM"` or `now`. |
| `--speed` | Still-air pace in mph (km/h with `--unit km`); default 17. |
| `-r, --ride-type` | `road` (avoid gravel) or `gravel` (seek it). |
| `--shapes` | `loop,lollipop,rectangle,out-and-back` (default the first three). |
| `--surface-source` | `ors` (default), `osm` (finer tags + bike lanes) or `both`. |
| `--ride-area` | `auto`, a compass direction (`south`), or a place / `lat,lng` to stage to. |
| `--classify` | Detect the terrain and adapt the tuning (weights, shapes, quiet zones). Off by default. |
| `--refine` | Nudge the top routes' corners to squeeze out a better score (more API calls). |
| `--corrections / --no-corrections` | Apply your "I rode this" notes (on by default). |
| `--candidates` | How many routes to generate (default 10). |
| `-o, --out` | Output basename. |
| `--to-rwgps best\|all` | Also add the pick (or all three) to your Ride with GPS account. |

Other commands:

| Command | What it does |
|---|---|
| `classify -l PLACE` | Terrain archetype around a place (no ORS key needed). |
| `mark --between A --to B --surface unpaved --traffic quiet` | Teach it a road (also `--gpx ride.gpx` or repeated `--point lat,lng`). |
| `corrections` / `forget N` | List / delete your road notes. |
| `roads-import road-notes.txt` | Bulk road notes from a text file, one per line: `gravel, quiet: A -> B` (tags `gravel`, `paved`, `busy`, `quiet`). Creates a template if the file is missing; `--append` keeps old entries. |
| `rwgps-login` | Save your Ride with GPS credentials (`~/.windroute/rwgps.json`). |
| `import` | Download your recorded Ride with GPS trips (`--limit`, `--since`, `--refresh`). |
| `learn` | Rider profile + suggested weight changes from those trips (`--no-surface` is much faster). |
| `club-build` | Build club roads and exits (see [Club mode](#club-mode)). |

---

## Honest limitations

- **Traffic** has no free car-count feed; busy roads are inferred from road class, bike
  suitability, speed limits, lane counts, route numbers and your own notes.
- **Gravel** relies on OpenStreetMap `surface` tags, which are incomplete. When they're
  sparse you get a *low surface-data confidence* flag; Street View still wins.
- **Wind** is a forecast interpolated between the start and six points around it; the
  shelter weighting uses land cover within 200 m, not tree lines or buildings exactly.
  Your pace is a model (still-air pace ∓ a quarter of the head/tailwind).
- **Ranking** compares a handful of generated routes, not every possible one.
- **House numbers**: Esri, OSM and the Census between them find most US addresses; when
  none does, you'll see an "approximate start" — drop a pin.
- **Ride-area staging** uses open farmland as "quiet country", so it shines in grid
  farmland. **`--classify`** is calibrated on real rides only for flat grid farmland.
- **Free hosting**: ORS's free tier (~2,000 calls/day) is enough for a handful of riders,
  not a public launch.

## Project layout

```
windroute/
  planner.py      the shared planning pipeline every front-end calls (plan_routes)
  engine.py       facade re-exporting the core modules as one `engine.*` namespace
  models.py       data containers (Wind, WindField, Candidate, RouteOption)
  geometry.py     geometry + compass helpers
  geocode.py      geocoding + type-ahead (Esri / Photon / Census / Open-Meteo / Nominatim)
  wind.py         hourly wind field over the ride area + historical wind
  exposure.py     land-cover shelter map (how sheltered each stretch is from the wind)
  routing.py      route generation + shapes (OpenRouteService), refinement
  scoring.py      weights, scoring, route-option selection
  workout.py      workout-aware planning: effort windows, fit ranking, Intervals.icu text
  surface.py      OSM/Overpass road data: surface, bike lanes, speed limits, service roads, stops
  conditions.py   temperature, rain, ice, daylight; best start times
  cafes.py        optional cafe stop; hours.py reads its opening hours
  existing.py     routes you already have (Ride with GPS, GPX, TCX)
  recent.py       overlap with recently sent routes (avoid_recent)
  naming.py       route names, from the bundled place list in data/
  store.py        optional Upstash storage that survives a deploy
  regions.py      terrain archetype classifier (--classify)
  zones.py        quiet riding-zone detection (--ride-area)
  corrections.py  personal "I rode this" notes + road-notes parser
  rwgps.py        Ride with GPS client (trip import, route upload)
  learn.py        trip analysis -> rider profile + suggested weights
  club.py         club mode: club starts, club roads + exits
  cues.py         turn-by-turn cues + TCX course files
  render.py       map image + GPX output
  cli.py          the CLI (typer + rich)
webapp.py         the web front-end (Flask)
mcp_server.py     the Claude connector (MCP tools over the planner)
asgi.py           production app: Flask site + MCP endpoint (uvicorn)
discord_bot.py    club /route slash command (Discord interactions endpoint)
templates/        HTML: app shell, plan form, results, share, about
static/           app.js (form, address search, When), map.js (map, routes, elevation),
                  wind.js (wind along a route), share.js, rwgps.js (send button),
                  shell.js (panel polish), style.css, vendor/ (Leaflet), out/ (generated, swept hourly)
club/             club.json + club_data.json (raw rides git-ignored)
tests/            offline unit tests (pytest; conftest.py at the root)
docs/             archive/ (finished work plans), brand/ (Discord icon)
scripts/          register_discord_commands.py, build_places.py (rebuilds the place list)
run.bat           double-click local launcher
Procfile          start command for a host
pyproject.toml    package metadata; requirements*.txt = runtime / dev deps
.github/          CI: tests on Python 3.11 + 3.13
```

Every front-end is a thin layer over `planner` — add one by calling it, never by
reimplementing the pipeline. Project context and decisions live in `PROJECT_CONTEXT.md`;
next steps in `GAME_PLAN.md`.

---

## License

windroute's own source is [MIT](LICENSE) — use, fork and host it freely, keeping the
copyright notice. That covers this code only, **not** the third-party data and services
below; keep their attributions too.

## Credits & data sources

windroute runs on free and open data. **If you share or host it, keep these
attributions** — several are required by license:

- **Routing** — [OpenRouteService](https://openrouteservice.org/) by
  [HeiGIT](https://heigit.org/), built on OpenStreetMap data.
- **Wind & place search** — [Open-Meteo](https://open-meteo.com/), licensed
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (credit **required**:
  *Weather data by [Open-Meteo.com](https://open-meteo.com/)*). Fallback: the U.S.
  [National Weather Service](https://www.weather.gov/) (public domain).
- **Wind shelter** — [Esri 10 m land cover](https://livingatlas.arcgis.com/landcover/)
  by Impact Observatory, Microsoft and Esri (Sentinel-2),
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (credit **required**).
- **Address search** — the
  [Esri World Geocoding Service](https://www.esri.com/en-us/arcgis/products/arcgis-location-platform/services/geocoding)
  (powered by Esri; Esri's terms apply), the
  [US Census Geocoder](https://geocoding.geo.census.gov/) (public domain),
  [Photon](https://photon.komoot.io/) by [komoot](https://www.komoot.com/) and
  [Nominatim](https://nominatim.org/).
- **Place names in route names** — [GeoNames](https://www.geonames.org/),
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (credit **required**); a copy
  trimmed to name, location, population and country ships in `windroute/data/`.
- **Map, surface & road data** — © [OpenStreetMap](https://www.openstreetmap.org/copyright)
  contributors, [ODbL](https://opendatacommons.org/licenses/odbl/), read through the
  [Overpass API](https://overpass-api.de/) and its public mirrors.
- **Basemap tiles** — [OpenStreetMap](https://operations.osmfoundation.org/policies/tiles/),
  [CyclOSM](https://www.cyclosm.org) (hosted by [OpenStreetMap France](https://openstreetmap.fr))
  and [OpenTopoMap](https://opentopomap.org) (CC BY-SA). Free community services for light
  use — don't point a busy deployment at them.
- **Ride with GPS** — the [Ride with GPS](https://ridewithgps.com/) API, for trip import and
  route upload.
- **Intervals.icu** — workouts are written in [Intervals.icu](https://intervals.icu/)'s
  workout text format (no Intervals.icu API is called from here).

Built with Python, [Flask](https://flask.palletsprojects.com/),
[Leaflet](https://leafletjs.com/), the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk),
[uvicorn](https://www.uvicorn.org/), [a2wsgi](https://github.com/abersheeran/a2wsgi),
[waitress](https://github.com/Pylons/waitress), [staticmap](https://github.com/komoot/staticmap),
[Pillow](https://python-pillow.org/), [requests](https://requests.readthedocs.io/),
[Typer](https://typer.tiangolo.com/), [Rich](https://github.com/Textualize/rich),
[python-dateutil](https://github.com/dateutil/dateutil) and [PyNaCl](https://github.com/pyca/pynacl).

> OpenStreetMap and CC BY 4.0 expect attribution to be *visible to people viewing the
> maps*. The web app does this: the map corner credits the tile source, the panel footer
> credits routing, map, weather and land cover, and `/about` carries every credit above
> (geocoding included). Keep them if you fork or host it.

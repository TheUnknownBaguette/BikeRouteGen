# windroute

Generate **wind-smart cycling routes** from a few inputs — start point, distance,
ride time, ride type, your pace — and get back a **recommended route plus two
alternatives** (GPX files you import into Ride with GPS), shown on an interactive
map in the web app or as labelled map images from the command line.

The point of the *start time* and *pace* inputs: it pulls the hourly wind forecast
for the hours you'll actually be riding, then ranks candidate routes so you head
**out into the wind while fresh and get the tailwind home** — and if the forecast
says the wind will die or swing round mid-ride, it plans for the wind you'll
*meet*, not just the wind when you leave.

## What it does

1. Geocodes your start (a town, a full street address, or exact `lat,lng` — even
   Google-Maps degrees-minutes-seconds like `41°31'36.3"N 87°52'18.0"W`).
2. Pulls the hourly wind forecast for the ride window at your start **and a ring of
   points around it** (Open-Meteo, free, no key; US National Weather Service as a
   fallback), so it knows how the wind changes over time and across the area.
3. Generates candidate routes of your target distance (OpenRouteService) in
   several shapes — loop, lollipop, wind-aligned rectangle, optional out-and-back.
   Loops are built as clean geometric polygons through the road grid (no tangled,
   spurry routing). They're aimed at the heading the forecast favors, which is
   usually — but not always — straight into the wind.
4. Rides each candidate at your pace (a little slower into headwinds, faster with
   tailwinds) and scores it on the wind it meets along the way, plus surface (avoid
   gravel on road rides, seek it on gravel rides), busy-highway avoidance, bike-lane
   bonus / multiuse-path penalty, tidiness, and distance. It returns a
   **recommendation plus two alternatives** — each leading on a different benefit
   (stronger wind line, quieter roads, more bike lane, or a closer distance) and a
   genuinely different ride. The CLI writes `route.png/.gpx` (pick), `route-alt1.*`,
   `route-alt2.*`; the web app shows every candidate on a map.
5. Optionally **stages** the ride to quieter country (`--ride-area`): transit to
   the nearest good quiet riding zone — or one in a compass direction you choose
   (e.g. `south`) — loop on the wind there, and ride home.

---

## First-time setup (PowerShell)

> **Only want the web app?** You can skip steps 2–3 below — `run.bat` builds the
> virtual environment and installs dependencies for you the first time you launch
> it. You just need [Python](https://www.python.org/downloads/) on your PATH and an
> OpenRouteService key (steps 4–5). The full setup here is for the command line.

Run these once. They assume you're in the project folder.

```powershell
# 1. Go to the project folder (wherever you cloned it)
cd path\to\BikeRouteGen

# 2. Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1
#    If activation is blocked by execution policy, allow it for your user once:
#    Set-ExecutionPolicy -Scope CurrentUser RemoteSigned

# 3. Install dependencies
pip install -r requirements.txt

# 4. Get a free OpenRouteService key (one-time, in a browser):
#    https://openrouteservice.org/dev/#/signup
#    The free plan is 2,000 route requests a day (a plan uses about 12-15).

# 5. Save the key permanently to your Windows user environment
[Environment]::SetEnvironmentVariable("ORS_API_KEY", "PASTE_YOUR_KEY_HERE", "User")
```

The key is now stored for your Windows user, so **every new PowerShell window
picks it up automatically** — you don't set it again.

> If you set the key in a terminal that was *already open*, that one session
> won't see it yet. Either open a fresh terminal, or load it into the current
> one with:
> ```powershell
> $env:ORS_API_KEY = [Environment]::GetEnvironmentVariable("ORS_API_KEY","User")
> ```

---

## Easiest: the local web app (no terminal)

After the one-time setup above, you can skip PowerShell entirely:

**Double-click `run.bat`.** On first run (or on a new machine) it builds the local
Python environment for you, then starts a local server and opens your browser to
`http://127.0.0.1:5000`. The app is a full-screen map with a side panel (a bottom
sheet on phones). A plan takes ~20–40 s (same routing + wind services as the CLI).

**Planning a ride**

- **Start point** — type a town or an exact street address, click the map to drop a
  pin exactly where you'll roll out, or use the "my location" button. Suggestions
  favor places near the area on the map, narrow instantly as you type, and clicking
  into the box offers your recent starts. If OpenStreetMap doesn't know your house
  number, the list says so (pick the street or drop a pin), and a plan that could only
  find the street shows an "approximate start" warning.
- **Distance**, **your pace** (your usual speed in still air — default 17 mph), **ride
  type**, and **when** you're riding. An *advanced* block adds shapes, surface source,
  ride-area staging, tolerance, candidate count, and terrain tuning.

**Reading the results**

- Every candidate is drawn on one map; the three **top picks** are in distinct colors
  and the rest show with **All routes**. Click a card, click a route on the map, use
  ↑/↓, or (on a phone) swipe the cards to select one: the map zooms to it, small
  chevrons show the direction of travel, and its **elevation profile** appears below.
- **Wind along your route** — the selected route gets an arrow about every 2 miles
  showing where the wind will be blowing *when you get there*, colored by how it hits
  you: red headwind, amber crosswind, green tailwind. Hover one for the mile, time, and
  speed. The same colors run as a strip under the elevation profile. Turn them off with
  the **Wind** button.
- **Map styles** — *Map* (clean, with a dark version in dark mode), *Cycling*
  ([CyclOSM](https://www.cyclosm.org): bike lanes, trails and surfaces drawn on the
  map), and *Topo* (OpenTopoMap). Click anywhere for a Street View link.
- **Download GPX** on any card, **Edit plan** to go back to the form with your inputs
  still filled in, and **Share** to copy a link to the routes (see below).

A footer **About** link covers privacy and the ride-safety disclaimer.

It runs only on your own machine (`127.0.0.1`, not exposed to your network) and reads
`ORS_API_KEY` just like the CLI. To stop it, close the terminal window it opened.

> `run.bat` is self-healing: if the environment is missing, or was copied/synced
> from another computer (a virtualenv can't be moved between machines), it rebuilds
> it automatically before launching.

> Same engine underneath — the web app and the CLI both call `windroute.planner`, so
> they always agree.

### Share links

**Share** on a results page copies a link (on a phone it opens the share sheet). The
routes travel *inside the link itself* — simplified to within a few metres, compressed,
and stored after the `#` — so nothing is saved on the server, the link never expires,
and the server never even sees the route. Anyone who opens it gets the same map, cards,
wind arrows, and GPX downloads (built in their browser). Links run ~5,000 characters for
three routes, which messaging apps handle fine but SMS may not.

## Share it with friends (free hosting)

Host the web app once and your friends just open a link — no install, no API key,
no commands on their end. Your key stays a server-side secret.

On a free host like [Render](https://render.com):

1. Make sure your code is pushed to GitHub.
2. Create a new **Web Service** and connect this repo.
3. **Build command:** `pip install -r requirements.txt`
   **Start command:**
   `uvicorn asgi:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*" --no-access-log --workers 1`
   (the site plus the optional Claude connector, see [Use with Claude](#use-with-claude);
   `waitress-serve --listen=*:$PORT webapp:app` still works for the site alone)
4. Add an environment variable **`ORS_API_KEY`** = your key (mark it secret).
5. Deploy, then share the service URL.
6. Optional, **Send to Ride with GPS** buttons on the route cards: add the secrets
   `RWGPS_API_KEY` and `RWGPS_AUTH_TOKEN` (the same pair `rwgps-login` takes). Routes go
   into *that* account and are made public, so a separate account just for this works
   well. Add `RWGPS_SEND_PASSPHRASE` too if you want the button to ask for a passphrase
   before anyone can use it.

`uvicorn` (in `requirements.txt`) serves `asgi.py`: the Flask site plus, when
`MCP_SECRET` is set, the Claude connector. Keep `--workers 1` (the rate limits live in
memory) and `--no-access-log` (the connector's secret is in its URL path). The same
command runs on your own server later (see below). Point an uptime pinger at
`/healthz`: it answers `ok` without doing any work.

Because the hosted form is reachable by others, the web app ships with sensible
defaults for a small public instance: security headers (CSP, `X-Frame-Options`,
HSTS over HTTPS), server-side input limits, a per-IP rate limit on planning (each
plan makes ~12–15 routing calls, so this protects your free-tier quota), and a
visible **About / privacy / disclaimer** page (`/about`). None of it needs
configuration — it's on by default.

> **Never commit your API key** — the repo is public, so a committed key gets
> scraped and revoked. Keep it in the host's secret env var only.
>
> **Limits:** the OpenRouteService free tier is ~2,000 routing calls/day and one
> plan uses ~12–15, so it's good for a handful of friends (~130 plans/day shared),
> not a public launch. Free hosts also sleep after idle, so the first request after
> a quiet spell can take ~a minute to wake.

## Use with Claude

BikeRouteGen can be a **custom connector** in claude.ai, so Claude (say, as your
cycling coach reading your plan from Intervals.icu) can plan the ride, place the
workout's efforts on it and write a matching distance-based workout to your calendar.

**1. On Render** (the existing service), Environment:

| Variable | Value |
|---|---|
| `MCP_SECRET` | a long random string (32+ letters/digits; make one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`) |
| `MCP_SAVED_STARTS` | optional, your own starts, kept out of the public repo: `[{"name": "Home", "lat": 41.88, "lng": -87.63}]` |
| `ORS_API_KEY` | already set |
| `RWGPS_API_KEY`, `RWGPS_AUTH_TOKEN` | optional, for `send_to_rwgps` (already set if the site's button works) |

Set the start command to the `uvicorn asgi:app ...` line above (Render's dashboard
start command wins over the `Procfile`), then deploy.

**2. In claude.ai:** Settings → Connectors → **Add custom connector**, URL
`https://bikeroutegen.onrender.com/mcp/<MCP_SECRET>`, no authentication. Anyone with
that URL can plan routes on your ORS key (still capped by the site's rate limit and
daily cap), so treat it like a password; change `MCP_SECRET` to revoke it.

**Tools**

| Tool | What it does |
|---|---|
| `plan_route` | start (saved start name, address or `lat,lng`), distance + unit, local start time (required: the server clock is UTC), pace, ride type, optional shapes / ride area / direction / `workout`. Returns a `plan_id`, and per route option: distance, climb, time, wind (summary, headwind/tailwind share), road notes, effort placements, the Intervals.icu workout text, and a share link. If a plan takes over ~20 s it answers `status: running`; then Claude calls `get_plan`. |
| `get_plan` | the result of a running (or recent) plan. Plans are kept 6 h. |
| `get_route_file` | GPX or TCX download link (1 h) with course points at every effort's start and end. |
| `send_to_rwgps` | uploads the route (TCX, with turn cues + effort points) and returns its Ride with GPS URL. |
| `get_wind` | hourly wind (speed, gusts, direction) at a point or saved start: indoor or outdoor? |
| `list_saved_starts` | the club starts plus `MCP_SAVED_STARTS`. |

A `workout` looks like this (`prefer`: `headwind` (default), `any`, `climb`, `flat`;
`efforts: []` is an endurance ride and leaves the ranking exactly as without it):

```json
{"efforts": [
   {"label": "Tempo 1", "duration_min": 12, "target_pct_ftp": [78, 83], "prefer": "headwind", "cadence_rpm": 78},
   {"label": "Tempo 2", "duration_min": 12, "target_pct_ftp": [78, 83], "prefer": "headwind", "cadence_rpm": 78}],
 "warmup_min": 15, "min_gap_min": 8, "ftp_w": 221}
```

Each effort goes on a straight stretch (no real turns inside it) long enough to hold
it at the effort's speed in that wind, after the warm-up, in order, with the gap
between. Routes that fit every effort are ranked first; the ones that don't say why
("only one straight headwind stretch of 12+ min").

**Example conversation**

> **You:** Plan Saturday's ride.
>
> **Claude:** *(reads Saturday from Intervals.icu: 2x12 min tempo, ~2 h)* Wind's
> 11-12 mph from the SSW all morning. Planning from CBC... *(calls `plan_route` with
> start "CBC", 36 mi, 2026-12-19T09:00, 17 mph, the 2x12 tempo workout)* The top pick
> is a 33 mi lollipop: Tempo 1 runs south on CR 1200E from km 6.5 (11.6 mph headwind)
> until the left onto CR 700N; Tempo 2 south on CR 1500E from km 20; tailwind home on
> CR 1200E. Want it on your calendar and in Ride with GPS?
>
> **You:** Yes.
>
> **Claude:** *(calls `send_to_rwgps`, then writes the returned Intervals workout to
> Saturday)* Done: ridewithgps.com/routes/..., and Saturday's workout now has these
> steps:
> `- Warmup 6.5km 63-70%` / `- Tempo CR 1200E 4.9km 78-83% 78rpm` /
> `- Easy via CR 600N 8.9km 60-68%` / `- Tempo CR 1500E 4.9km 78-83% 78rpm` /
> `- Endurance Home CR 1200E 25.5km 65-72%` / `- Cooldown 3km 50%`

**Later:** OAuth instead of the secret URL (the MCP SDK supports it) if anyone else
ever uses the connector.

### A club version (club mode)

The same app can run as a site for a cycling club: riders pick one of the club's start
points instead of typing an address, and routes strongly prefer the roads the club
already rides out of town. Everything else (wind, traffic, surface scoring) is the
same planner, so improvements reach both sites.

1. Put the club's rides (GPX or TCX) in `club/routes/` and edit `club/club.json`
   (club name, start points with `lat`/`lng`, and `club_road_weight`).
2. Build the club's roads and exits: `python -m windroute.cli club-build`. It writes
   `club/club_data.json` and prints the exits it found; set an exit's `enabled` or
   `home_only` there to change how it's used, and re-run after adding rides.
3. Turn it on in the host's environment: `CLUB_CONFIG=club/club.json`, plus
   `CLUB_HOSTS=routes.yourclub.org` to serve the club site only on that address (the
   same service keeps serving the normal site everywhere else; without `CLUB_HOSTS`
   the whole service is the club site), and optionally `CLUB_ORS_API_KEY` so club
   plans use the club's own routing quota. Point the address at the host with a
   CNAME record. `embed_on` in `club.json` lists the club website(s) allowed to show
   the planner inside one of their pages.

The raw ride files stay out of git (`.gitignore`); only `club_data.json` is needed to run.

### Self-hosting later (your own box)

When you have your own server, run the exact same command there — `waitress` is
cross-platform (Windows/Linux/Pi):

```bash
ORS_API_KEY=your_key  PORT=5000  HOST=0.0.0.0  waitress-serve --listen=*:5000 webapp:app
```

Set `ORS_API_KEY` in that machine's environment and open the port; no code changes.

## Everyday use (PowerShell)

Prefer the terminal? Once setup is done, a normal session is just two steps:

```powershell
# 1. Activate the environment
cd path\to\BikeRouteGen
.\.venv\Scripts\Activate.ps1

# 2. Plan a ride
python -m windroute.cli plan -l "Chicago, IL" -d 30 -s "2026-06-14 08:00" -r road
```

You'll get a ranked table in the terminal, then three route options, each written
as a `.png` map + a `.gpx` track. By default the files are **auto-named** from the
ride — date, distance, shape, and wind — e.g. `jun14-30mi-loop-Swind.gpx`,
`jun14-28mi-rectangle-Swind.gpx`, so they're easy to tell apart on a head unit
instead of all being "route". (Pass `-o myride` to force `myride.gpx` /
`myride-alt1.*` / `myride-alt2.*` instead.) Import whichever GPX you like into
Ride with GPS to refine.

### More examples

```powershell
# Start from an exact address or coordinates (most precise — use this for a
# specific bike-path access point a town centroid would miss)
python -m windroute.cli plan -l "41.8789,-87.6359" -d 25 -s now -r road

# Gravel ride, distance in miles, cross-check surface against OpenStreetMap
python -m windroute.cli plan -l "Champaign, IL" -d 40 --unit mi -r gravel --surface-source both

# Auto-detect the good quiet riding zone and stage the ride to it
python -m windroute.cli plan -l "Chicago, IL" -d 40 --unit mi --ride-area auto

# Adapt the tuning to the local terrain (handy when riding away from home)
python -m windroute.cli plan -l "Asheville, NC" -d 30 --classify
```

### `plan` options

| Option | Meaning |
| --- | --- |
| `-l, --location` | Town (`"Chicago, IL"`), street address, or `lat,lng` / DMS coords. |
| `-d, --distance` | Target ride distance (total, including any transit). |
| `--unit` | `mi` (default) or `km`. |
| `-t, --tolerance` | Free +/- distance buffer; only distance beyond it is penalized (default 3). |
| `-s, --start` | `"YYYY-MM-DD HH:MM"` or `now`. Sets when the ride starts, so it scores the forecast for the hours you'll be out. |
| `--speed` | Your usual pace in still air, in mph (or km/h with `--unit km`); default 17. You're modeled a little slower into headwinds and faster with tailwinds, which decides what wind each part of the route meets. |
| `-r, --ride-type` | `road` (avoid gravel) or `gravel` (seek it). |
| `--shapes` | Comma list: `loop,lollipop,rectangle,out-and-back` (default `loop,lollipop,rectangle`). `loop` is a clean polygon (different roads out and back); `lollipop` rides a stem out, loops the far end, stems back; `rectangle` is a long leg into the wind, a short crosswind jog, and a long parallel leg home (great in grid country); `out-and-back` retraces the same roads (opt-in). |
| `--surface-source` | `ors` (default), `osm` (finer OSM tags + bike lanes), or `both` (cross-check). |
| `--ride-area` | `auto` to stage to the nearest quiet zone, a compass direction (`south`, `SSE`) to stage to the best quiet zone that way, or a place / `lat,lng` to force one. Omit for a normal ride from the start. |
| `--classify` | Detect the terrain (grid-farmland, mountain, suburban, coastal, …) and **adapt the tuning to it** — weights, route shapes, quiet-zone scoring, and a region-normalized busy penalty. Off by default (your home grid-farmland results are unchanged without it). |
| `--refine` | Local-search the top routes: nudge their corners and re-route to squeeze out a better score, keeping length in tolerance. Costs a few extra routing calls; off by default. |
| `--corrections / --no-corrections` | Apply your personal "I rode this" cache (on by default). |
| `--candidates` | How many routes to generate and rank (default 12; more = better odds, slower, more API calls). |
| `-o, --out` | Output file basename. Omit to auto-name each file by date/distance/shape/wind (e.g. `jun14-30mi-loop-Swind.gpx`); pass a name to force `<name>.*` / `<name>-alt1.*`. |
| `--api-key` | ORS key override (normally read from `ORS_API_KEY`). |
| `--to-rwgps best\|all` | Also add the recommended route (or all three) to your Ride with GPS account (login from `rwgps-login`). |

### Terrain-aware tuning (`--classify`)

The scoring was tuned for flat Illinois grid-and-farmland riding. Add `--classify` and the tool
first reads the terrain around your start — grid-farmland, forested-rolling, mountain,
suburban-sprawl, coastal, arid-open — and adapts: which route **shapes** make sense (e.g. it drops
the grid-only "rectangle" in the mountains), the **weights** (wind matters a little less where the
terrain dominates), what counts as a good **quiet zone** (farmland in the grid, forest in the hills,
the shore on the coast), and it normalizes the busy-road penalty to the local network so unavoidable
arterials don't sink every route. It's **off by default**, so your home-region results don't change
unless you ask for it.

Just want to see what terrain a place is? `classify` needs no API key (it only reads OpenStreetMap +
elevation):

```powershell
python -m windroute.cli classify -l "Asheville, NC"
```

### Personal "I rode this" corrections

Teach the tool ground truth it can't see — a road that's really gravel, or really
busy — and it's applied on top of the surface data on every future plan.

```powershell
# Mark a road you routed by its endpoints as unpaved and quiet
python -m windroute.cli mark --between "Mahomet, IL" --to "Fisher, IL" --surface unpaved --traffic quiet

# Mark from a recorded ride, or from points you trace
python -m windroute.cli mark --gpx "ride.gpx" --surface unpaved
python -m windroute.cli mark --point "40.11,-88.24" --point "40.12,-88.25" --traffic busy

python -m windroute.cli corrections        # list what's on file
python -m windroute.cli forget 2           # delete by number or label
```

**Bulk notes from a text file.** Instead of one `mark` at a time, keep a plain-text
list of roads and import it in one go:

```powershell
# Creates road-notes.txt (a commented template) if it doesn't exist yet
python -m windroute.cli roads-import road-notes.txt
```

Edit the file — one road per line, `<tags>: <A> -> <B>` — then run it again:

```text
# road-notes.txt
gravel: Manhattan, IL -> Symerton, IL
busy:   41.8500,-87.6500 -> 41.8400,-87.6500
gravel, quiet: 100 N Main St, Joliet, IL -> Plainfield, IL
```

Tags are `gravel`, `paved`, `busy`, `quiet` (combine with commas). Each line's two
endpoints are geocoded and the road between them is traced into your correction
cache. Pick endpoints *on* the road (addresses or `lat,lng` pins are most reliable).
Re-running re-syncs the file (replaces its earlier import); pass `--append` to keep
old entries.

---

## Honest limitations

- **Traffic** isn't a clean free data layer. Routes are steered off busy roads using
  proxies: ORS road class and bike-suitability ratings, OpenStreetMap speed limits,
  lane counts and route numbers (US / state routes), and any busy roads you mark
  yourself. There's no per-road car-count feed, so eyeball + correct as you go.
- **Gravel** relies on OpenStreetMap `surface` tags, which are incomplete. Treat
  the gravel % as a hint; `--surface-source osm`, `both`, and your correction
  cache are how you inject reality. Street View still wins for surface truth. When the
  tags are sparse, the tool now says so — a **low surface-data confidence** flag rather
  than a confidently-wrong gravel figure.
- **Wind optimization** ranks a handful of generated routes rather than searching
  exhaustively. More `--candidates` improves the odds at the cost of speed/API calls.
- **The wind is a forecast, and your pace is a model.** Timing assumes your still-air
  pace minus a quarter of the headwind (plus a quarter of any tailwind); real days vary.
  The wind is interpolated between hourly forecasts at the start and six points around
  it, so very local effects (a lakefront breeze, a tree-lined road) aren't captured.
- **House numbers** come from OpenStreetMap, which is often missing them in suburbs.
  When it is, you'll be told the start is approximate — drop a pin for an exact start.
  The address search uses the free public Photon server, so a brand-new search can take
  a second or two (repeats are instant).
- **Ride-area staging** uses open farmland as its "quiet country" proxy, so it
  shines in grid/cornfield regions and is weaker where good riding isn't farmland.
- **Terrain adaptation** (`--classify`) is calibrated against real rides only for flat
  grid-farmland; other terrains use sensible first-pass weights, so treat its tuning
  away from home as a reasonable default rather than a finely-tuned one.

## Project layout

```
windroute/
  engine.py       compatibility facade re-exporting the core modules below as one flat
                  `engine.*` namespace (call sites import from here)
  models.py       data containers (Wind, WindField, Candidate, RouteOption)
  geometry.py     pure geometry + compass helpers
  geocode.py      geocoding (towns, addresses, coords) + type-ahead autocomplete
  wind.py         wind forecast (hourly field over the ride area) + historical wind
  routing.py      route generation + shapes (OpenRouteService), refinement
  scoring.py      weights, scoring, route-option selection
  planner.py      the shared planning pipeline every front-end calls (plan_routes)
  regions.py      classify the terrain archetype around a start (for --classify / classify)
  zones.py        auto-detect a quiet riding zone, by direction or nearest (for --ride-area)
  surface.py      OpenStreetMap/Overpass surface + bike-lane + gravel-quality source; provider registry
  corrections.py  the personal "I rode this" correction cache + road-notes parser
  rwgps.py        Ride with GPS API client (trip history for `learn`; route upload)
  learn.py        analyse imported trips -> rider profile + per-region clusters + suggested weight changes
  render.py       map image + GPX output
  cli.py          the CLI wrapper (typer + rich)
  workout.py      workout-aware planning: effort windows, fit ranking, Intervals.icu text
webapp.py         the local/hosted web front-end (Flask)
mcp_server.py     the Claude connector (MCP tools over planner + webapp.build_results)
asgi.py           production app: the Flask site + the MCP endpoint (uvicorn)
discord_bot.py    optional Discord front-end (thin over planner; not wired in)
templates/        web app HTML: app shell (app, _stage, _macros), plan form (index),
                  results, shared links (share), about
static/           web app assets: style.css, app.js (form + address search), map.js
                  (map, routes, elevation), wind.js (wind along a route), share.js
                  (share links), vendor/ (Leaflet), out/ (generated GPX, swept hourly)
tests/            offline unit tests — run with `pytest` from the project root
run.bat           double-click launcher for the web app (self-builds the venv)
Procfile          production start command for a host (uvicorn asgi:app)
```

Every front-end is a thin layer over `planner` (orchestration) + `engine`/`render`
(logic + output) — to add one, import them and call them; never reimplement the
pipeline.

---

## License

windroute's own source is released under the [MIT License](LICENSE) — use, fork, and
host it freely, just keep the copyright notice. The MIT license covers this code only,
**not** the third-party data/services below (OpenStreetMap/ODbL, Open-Meteo/CC BY 4.0,
etc.); keep those attributions too.

---

## Credits & data sources

windroute runs entirely on free and open data. **If you share or host it, please
keep these attributions** — a couple are required by license:

- **Routing** — [OpenRouteService](https://openrouteservice.org/) by
  [HeiGIT](https://heigit.org/), which is built on OpenStreetMap data.
- **Wind & geocoding** — [Open-Meteo](https://open-meteo.com/). Open-Meteo data is
  licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), so this credit
  is **required**: *Weather data by [Open-Meteo.com](https://open-meteo.com/).*
- **Wind fallback (US)** — the U.S. [National Weather Service](https://www.weather.gov/)
  (`api.weather.gov`); public-domain, used when Open-Meteo is unavailable.
- **Maps, geocoding & surface data** — © [OpenStreetMap](https://www.openstreetmap.org/copyright)
  contributors, licensed under the [ODbL](https://opendatacommons.org/licenses/odbl/).
  Accessed via [Nominatim](https://nominatim.org/) (address geocoding), the
  [Overpass API](https://overpass-api.de/) (surface / bike-lane / farmland tags), and
  [Photon](https://photon.komoot.io/) by [komoot](https://www.komoot.com/) (the
  type-ahead location autocomplete in the web form).
- **Basemap tiles** — © OpenStreetMap contributors. The CLI's route images and the web
  app's *Map* style use the OpenStreetMap
  [tile servers](https://operations.osmfoundation.org/policies/tiles/); the *Cycling*
  style is [CyclOSM](https://www.cyclosm.org), hosted by
  [OpenStreetMap France](https://openstreetmap.fr); the *Topo* style is
  [OpenTopoMap](https://opentopomap.org) (CC-BY-SA). All are free community services
  for light use — don't point a busy public deployment at them.
- **Trip history** — the [Ride with GPS](https://ridewithgps.com/) API, used by the
  `learn` command on your own recorded rides.

Built with Python and [Flask](https://flask.palletsprojects.com/),
[Leaflet](https://leafletjs.com/) (the web map),
[staticmap](https://github.com/komoot/staticmap), [Pillow](https://python-pillow.org/),
[requests](https://requests.readthedocs.io/), [Typer](https://typer.tiangolo.com/),
[Rich](https://github.com/Textualize/rich), [python-dateutil](https://github.com/dateutil/dateutil),
and [waitress](https://github.com/Pylons/waitress).

> **Note:** OpenStreetMap and CC BY 4.0 both expect the attribution to be *visible to
> people viewing the maps*, not only in this README. The web app already does this —
> the map's corner credits the tile source in use, and the side panel's footer (or the
> page footer on `/about`) shows the routing, map, and weather credits with links. Keep
> those (and the `/about` page) if you fork or host it.

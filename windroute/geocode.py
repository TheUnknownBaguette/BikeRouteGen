"""Geocoding + type-ahead place suggestions (Esri / Photon / Census / Open-Meteo / Nominatim)."""
from __future__ import annotations

import concurrent.futures
import logging
import os
import re
import threading
import time

import requests


GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_URL = "https://photon.komoot.io/api"   # OSM geocoder built for type-ahead
# US Census geocoder: free, no key, knows nearly every US house number (OSM often
# lacks suburban ones). Needs the street plus a town/state, so it only backs up a
# Photon street match (which supplies them).
CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
PHOTON_TIMEOUT_S = 3      # answers in ~1 s; past this, fail fast and fall back
CENSUS_TIMEOUT_S = 4
# Esri's World Geocoding Service: the best free house-number coverage we found (it
# finds suburban and lake-lane addresses that OSM and the Census miss) and ~0.2 s
# per lookup. ESRI_API_KEY (an ArcGIS Location Platform key) is sent when set;
# without one the service still answers today, and every other source stays as a
# fallback if it stops.
ESRI_URL = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer"
ESRI_TIMEOUT_S = 3
CENSUS_STATE_URL = "https://geocoding.geo.census.gov/geocoder/geographies/coordinates"

_log = logging.getLogger(__name__)
_photon_warned = [0.0]    # last time a Photon failure was logged (once a minute)
# Sent to every outside service. Nominatim, the OSM tile servers and the US NWS all
# ask for a User-Agent that names the app and gives a way to reach its maintainer.
USER_AGENT = ("windroute/0.1 (cycling route planner; "
              "+https://github.com/TheUnknownBaguette/BikeRouteGen)")


# --------------------------------------------------------------------------- #
# Geocoding (Open-Meteo / Nominatim / Photon, free, no key)
# --------------------------------------------------------------------------- #
_US_STATES = {
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA","HI","ID","IL","IN","IA",
    "KS","KY","LA","ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ",
    "NM","NY","NC","ND","OH","OK","OR","PA","RI","SC","SD","TN","TX","UT","VT",
    "VA","WA","WV","WI","WY","DC",
}


ADDRESS_NOT_FOUND = ("Couldn't find that address. Pick one of the suggestions as you "
                     "type, or click the map to drop your start exactly where you'll "
                     "roll out.")


MAX_PLACE_CHARS = 200     # no real address is longer


def check_length(text, what: str, most: int = MAX_PLACE_CHARS):
    """ValueError for over-long text: some of the parsing below takes seconds on
    thousands of characters, and it would hold up the whole site."""
    if text is not None and len(str(text)) > most:
        raise ValueError(f"That {what} is too long (at most {most} characters).")


def house_number(place: str):
    """The leading house number of an address ("233 S Wacker Dr" -> "233"), or None."""
    m = re.match(r"\s*(\d+[A-Za-z]?)\s+\S", place or "")
    return m.group(1) if m else None


_DIRECTIONS = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east",
               "west", "northeast", "northwest", "southeast", "southwest"}


def street_core(place: str):
    """The street's name word in a typed address ("1004 W Clark St" -> "clark"),
    skipping the house number and any direction; None if there isn't one yet."""
    words = re.findall(r"[a-z0-9]+", (place or "").lower())
    if words and house_number(place) and words[0] == house_number(place).lower():
        words = words[1:]
    for w in words:
        if w not in _DIRECTIONS:
            return w
    return None


_ABBREV = {"st": "street", "ave": "avenue", "av": "avenue", "rd": "road", "ln": "lane",
           "dr": "drive", "ct": "court", "blvd": "boulevard", "pl": "place",
           "cir": "circle", "ter": "terrace", "pkwy": "parkway", "hwy": "highway",
           "trl": "trail"}


def _street_words(text: str, drop_number: bool):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    if drop_number and words and re.fullmatch(r"\d+[a-z]?", words[0]):
        words = words[1:]
    return [_ABBREV.get(w, w) for w in words if w not in _DIRECTIONS]


def same_street(place: str, label: str):
    """True when `label`'s street plausibly is the one typed in `place`: the typed
    words after the house number match the label's street words in order (the last
    may be half-typed; St/Ln/Ave... count as Street/Lane/Avenue; leaving the suffix
    off is fine; words past the street - a town - are ignored). So "1004 W Clark St"
    doesn't accept "1004 West Main Street", nor "12 harbor po" "12 Harbor Pass"."""
    typed = _street_words(place, drop_number=bool(house_number(place)))
    street = _street_words((label or "").split(",", 1)[0], drop_number=True)
    if not typed:
        return True
    i = 0
    for t in typed:
        if i == len(street):
            break                                  # past the street: town, state, ZIP
        if street[i].startswith(t):
            i += 1
            continue
        if i and all(w in _SUFFIXES for w in street[i:]):
            break                                  # suffix left off, then the town
        return False
    return i > 0


_SUFFIXES = {"st", "street", "ave", "av", "avenue", "rd", "road", "ln", "lane", "dr",
             "drive", "ct", "court", "blvd", "boulevard", "way", "pl", "place", "cir",
             "circle", "ter", "terrace", "pkwy", "parkway", "hwy", "highway", "trl",
             "trail"}


def _street_coverage(place: str, street: str):
    """How many of `street`'s name words (not directions or suffixes like Lane)
    appear in the typed `place`; ranks "Harbor Point Lane" above "Harbor Lane"
    for "12 harbor point lane"."""
    typed = re.findall(r"[a-z0-9]+", (place or "").lower())
    names = [w for w in re.findall(r"[a-z0-9]+", (street or "").lower())
             if w not in _DIRECTIONS and w not in _SUFFIXES]
    return sum(1 for w in names
               if any(t == w or (len(t) >= 3 and w.startswith(t)) for t in typed))


def exact_address(place: str, label: str):
    """True when `label` carries the typed house number on the typed street."""
    return not missing_house_number(place, label) and same_street(place, label)


def missing_house_number(place: str, label: str):
    """The typed house number when the geocoded `label` doesn't carry it (the
    address resolved only to its street, so the start is approximate), else None."""
    num = house_number(place)
    if num and not re.match(rf"\s*{re.escape(num)}\b", label or "", re.I):
        return num
    return None


def geocode(place: str, near=None):
    """Return (lat, lng, label) for a location string.

    Accepts three forms, picked automatically so you can start a ride from an
    exact spot (e.g. the corner near your house that reaches the bike path),
    not just a town centroid:
      1. Raw coordinates ``"41.5358,-87.8890"`` -> used directly (most precise).
      2. A street address ``"233 S Wacker Dr, Chicago, IL"`` -> Photon (biased toward
         `near` = (lat, lng), the area on the rider's map, so "233 S Wacker" with no
         town still lands in Chicago), then OSM Nominatim.
      3. A town / "City, ST" name -> Open-Meteo (fast), falling back to Nominatim.

    An address that starts with a house number never falls back to a town-name
    match (that once turned "233 S Wacker" into the town of Wacker, IL, 150 km
    away). If only the street is found, its point is returned — the caller can
    tell with `missing_house_number` and say the start is approximate.
    """
    check_length(place, "place")
    coords = _parse_coords(place)
    if coords:
        lat, lng = coords
        return lat, lng, f"{lat:.5f}, {lng:.5f}"

    hit = _esri_best(place, near)
    if hit:
        return hit["lat"], hit["lng"], hit["label"]

    # Anything with a digit (house number, route number, ZIP) is address-like.
    if any(ch.isdigit() for ch in place):
        num = house_number(place)
        bias = None
        if near is not None:
            try:
                bias = (round(float(near[0]), 2), round(float(near[1]), 2))
            except (TypeError, ValueError, IndexError):
                bias = None
        street_only = None
        photon = _suggest_photon(place, 5, bias)
        for item in photon:
            if not num or exact_address(place, item["label"]):
                return item["lat"], item["lng"], item["label"]
            if same_street(place, item["label"]):
                street_only = street_only or item
        for item in (_census_from_photon(place, photon, bias)
                     or _census_direct(place, bias))[:1]:            # US house numbers
            return item["lat"], item["lng"], item["label"]
        try:
            hit = _geocode_nominatim(place)
            if not num or exact_address(place, hit[2]):
                return hit
            street_only = street_only or {"lat": hit[0], "lng": hit[1], "label": hit[2]}
        except (ValueError, requests.RequestException):
            pass
        if street_only:                            # the street, but not the number
            return street_only["lat"], street_only["lng"], street_only["label"]
        if num:
            raise ValueError(ADDRESS_NOT_FOUND)     # never guess a town for an address
        # e.g. "Mokena 60448": no house number, so a town match is fine below

    try:
        return _geocode_openmeteo(place)
    except (ValueError, requests.RequestException):
        return _geocode_nominatim(place)           # odd names, or Open-Meteo rate-limited


def _parse_coords(place: str):
    """Parse a coordinate pair into (lat, lng), or None if it isn't one.

    Handles decimal ``"41.5267,-87.8717"`` and the degrees-minutes-seconds form
    Google Maps copies, ``"41°31'36.3\"N 87°52'18.0\"W"``.
    """
    dms = _parse_dms(place)
    if dms:
        return dms
    parts = place.replace(" ", "").split(",")
    if len(parts) != 2:
        return None
    try:
        lat, lng = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
        return lat, lng
    return None


# DMS like 41°31'36.3"N — three numbers (deg/min/sec) then a hemisphere letter.
# Non-digit runs (\D+) absorb whatever symbols were used for °, ', ".
_DMS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\D+(\d+(?:\.\d+)?)\D+(\d+(?:\.\d+)?)\D*([NSEW])",
    re.IGNORECASE)


def _parse_dms(place: str):
    """Parse a 'D°M\\'S\"H D°M\\'S\"H' degrees-minutes-seconds pair, else None."""
    matches = _DMS_RE.findall(place.strip())
    if len(matches) != 2:
        return None
    lat = lng = None
    for deg, minu, sec, hemi in matches:
        val = float(deg) + float(minu) / 60.0 + float(sec) / 3600.0
        hemi = hemi.upper()
        if hemi in ("S", "W"):
            val = -val
        if hemi in ("N", "S"):
            lat = val
        else:
            lng = val
    if lat is None or lng is None:
        return None
    if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
        return lat, lng
    return None


def _geocode_openmeteo(place: str):
    """Town / "City, ST" geocoding via Open-Meteo (no key). Raises if not found."""
    params: dict = {"count": 1}
    # "City, ST" / "City, State" notation: strip the suffix and add country filter
    if "," in place:
        city_part, region_part = place.split(",", 1)
        region_part = region_part.strip()
        if region_part.upper() in _US_STATES or len(region_part) > 2:
            params["name"] = city_part.strip()
            params["country"] = "US"
        else:
            params["name"] = place
    else:
        params["name"] = place

    r = requests.get(GEOCODE_URL, params=params, timeout=20)
    r.raise_for_status()
    results = r.json().get("results")
    if not results:
        raise ValueError(f"Could not find a location matching {place!r}")
    top = results[0]
    label = ", ".join(
        p for p in (top.get("name"), top.get("admin1"), top.get("country_code")) if p
    )
    return top["latitude"], top["longitude"], label


def suggest_places(query: str, count: int = 6, near=None, street=None):
    """Type-ahead suggestions for a partial query — street addresses AND towns.

    Backs the web form's location autocomplete. Primary source is Photon
    (photon.komoot.io), an OSM geocoder purpose-built for autocomplete, so house
    numbers and streets resolve as you type — unlike Nominatim, whose usage policy
    forbids per-keystroke queries, or Open-Meteo, which only knows town centroids.
    Falls back to Open-Meteo town search if Photon is unavailable. Returns a list of
    ``{"label", "lat", "lng"}``; never raises (returns [] on any problem).

    `street` = {"street", "city", "state", "cc"}: a street the browser already found
    near the map (it asks Photon itself, since Photon refuses some servers). For a
    house-number query it's the street the Census lookup tries first.

    `near` = (lat, lng) biases Photon toward that area (the map the rider is looking
    at), so "Mok" finds Mokena before Mokpo — the right place shows up in fewer
    keystrokes. Results are cached briefly (typing, backspacing and retyping repeat
    the same prefixes, and the public Photon instance can take 1-3 s per query).
    """
    q = (query or "").strip()
    if len(q) < 2:
        return []
    bias = None
    if near is not None:
        try:
            bias = (round(float(near[0]), 1), round(float(near[1]), 1))   # ~10 km cells
        except (TypeError, ValueError, IndexError):
            bias = None
    hint = None
    if isinstance(street, dict) and street.get("street") and street.get("state"):
        hint = {"label": "", "lat": 0.0, "lng": 0.0, "_street": str(street["street"])[:80],
                "_city": (str(street.get("city") or "")[:60] or None),
                "_state": str(street["state"])[:40], "_cc": str(street.get("cc") or "").upper()[:3]}
    key = (q.lower(), count, bias,
           tuple(sorted((k, v) for k, v in hint.items() if k.startswith("_"))) if hint else None)
    hit = _SUGGEST_CACHE.get(key)
    if hit is not None and time.time() - hit[0] < SUGGEST_TTL_S:
        return hit[1]
    items = _suggest_photon(q, count, bias)
    if house_number(q) and not any(exact_address(q, it["label"]) for it in items):
        found = [it for it in _esri_find(q, bias, 3) if exact_address(q, it["label"])]
        if found:
            seen = {it["label"].lower() for it in found}
            items = found + [it for it in items if it["label"].lower() not in seen]
    if house_number(q) and not any(exact_address(q, it["label"]) for it in items):
        # OSM is missing this house number: ask the Census geocoder for it on the
        # street Photon found, and put the exact address first.
        found = (_census_from_photon(q, ([hint] if hint else []) + items, bias)
                 or _census_direct(q, bias))
        seen = {it["label"].lower() for it in found}
        items = found + [it for it in items if it["label"].lower() not in seen]
    if not items and not house_number(q):     # a town search can't match an address
        items = _suggest_openmeteo(q, count)
    items = [{k: v for k, v in it.items() if not k.startswith("_")} for it in items][:count]
    if items:                                   # don't cache an outage
        with _SUGGEST_LOCK:                     # the web server runs several threads
            while len(_SUGGEST_CACHE) >= SUGGEST_CACHE_MAX:
                _SUGGEST_CACHE.pop(next(iter(_SUGGEST_CACHE)))  # drop the oldest
            _SUGGEST_CACHE[key] = (time.time(), items)
    return items


SUGGEST_TTL_S = 15 * 60
SUGGEST_CACHE_MAX = 2000
_SUGGEST_CACHE: dict = {}                       # insertion-ordered: oldest first
_SUGGEST_LOCK = threading.Lock()


def _suggest_photon(query: str, count: int, bias=None):
    """Address + place suggestions from Photon (GeoJSON), optionally biased toward
    `bias` = (lat, lng). [] on failure."""
    params = {"q": query, "limit": count, "lang": "en"}
    if bias:
        params.update(lat=bias[0], lon=bias[1])
    try:
        r = requests.get(PHOTON_URL, params=params,
                         headers={"User-Agent": USER_AGENT}, timeout=PHOTON_TIMEOUT_S)
        r.raise_for_status()
        features = r.json().get("features") or []
    except (requests.RequestException, ValueError) as exc:
        if time.time() - _photon_warned[0] > 60:     # visible in the host's logs
            _photon_warned[0] = time.time()
            status = getattr(getattr(exc, "response", None), "status_code", None)
            _log.warning("Photon address search failed (%s): %s", status, exc)
        return []
    out, seen = [], set()
    for feat in features:
        props = feat.get("properties", {})
        coords = feat.get("geometry", {}).get("coordinates")        # [lng, lat]
        if not coords or len(coords) < 2:
            continue
        label = _photon_label(props)
        if label and label.lower() not in seen:
            seen.add(label.lower())
            out.append({"label": label, "lat": coords[1], "lng": coords[0],
                        # internal (stripped before it reaches the page): the parts
                        # a Census lookup of this street needs
                        "_street": props.get("street") or props.get("name"),
                        "_city": (props.get("city") or props.get("town")
                                  or props.get("village")),
                        "_state": props.get("state"),
                        "_cc": (props.get("countrycode") or "").upper()})
    return out


# Esri match types that pin a real place (not a ZIP centroid or a bare street).
_ESRI_EXACT = {"PointAddress", "Subaddress", "StreetAddress", "StreetAddressExt"}
_ESRI_PLACE = {"POI", "Locality", "PostalLoc", "StreetName", "StreetInt", "StreetMidBlock"}


def _esri_find(text: str, bias=None, count: int = 3):
    """Esri World Geocoding `findAddressCandidates` for free text, biased toward
    `bias` = (lat, lng). Returns ``{"label", "lat", "lng", "_score", "_type"}``
    items, best first; [] on any failure (never raises)."""
    params = {"SingleLine": text[:200], "f": "json", "maxLocations": count,
              "outFields": "Addr_type", "langCode": "en"}
    if bias:
        params["location"] = f"{bias[1]},{bias[0]}"
    key = os.environ.get("ESRI_API_KEY")
    if key:
        params["token"] = key
    try:
        r = requests.get(f"{ESRI_URL}/findAddressCandidates", params=params,
                         headers={"User-Agent": USER_AGENT}, timeout=ESRI_TIMEOUT_S)
        r.raise_for_status()
        data = r.json()
        cands = data.get("candidates") or []
    except (requests.RequestException, ValueError, AttributeError) as exc:
        _log.info("Esri geocode failed: %s", exc)
        return []
    out = []
    for c in cands:
        try:
            lat, lng = float(c["location"]["y"]), float(c["location"]["x"])
        except (KeyError, TypeError, ValueError):
            continue
        label = (c.get("address") or "").strip()
        if label:
            out.append({"label": label, "lat": lat, "lng": lng,
                        "_score": float(c.get("score") or 0),
                        "_type": (c.get("attributes") or {}).get("Addr_type", "")})
    return out


def _esri_best(place: str, near=None):
    """Esri's answer for a typed place when it's confidently the one meant: for an
    address with a house number, that number on the typed street; for anything
    else, a strong place/town match. None otherwise (the older chain then runs)."""
    bias = None
    if near is not None:
        try:
            bias = (round(float(near[0]), 2), round(float(near[1]), 2))
        except (TypeError, ValueError, IndexError):
            bias = None
    for it in _esri_find(place, bias, 3)[:1]:
        if it["_score"] < 90:
            return None
        if house_number(place):
            ok = it["_type"] in _ESRI_EXACT and exact_address(place, it["label"])
        else:
            ok = it["_type"] in _ESRI_EXACT | _ESRI_PLACE
        if ok:
            return {"label": it["label"], "lat": it["lat"], "lng": it["lng"]}
    return None


CENSUS_TOWNS = 2          # same-named streets in this many nearby towns get looked up


def _census_from_photon(query: str, photon_items, bias=None, limit: int = 3):
    """Exact US addresses for a typed house number that OSM lacks: the Census
    geocoder, asked for that number on the Photon streets that match the typed one
    (Photon supplies the town + state it needs). A street that runs through two
    towns (W Clark St in Champaign and Urbana) is looked up in both, side by side,
    so the rider can pick. When the address search found no such street (Photon
    ranks "1004" elsewhere above the right street with the number missing), the
    street alone is looked up near `bias` first. [] when the query has no house
    number, no matching US street turns up, or Census has nothing / fails."""
    num = house_number(query)
    if not num or not street_core(query):
        return []

    def streets(items):
        out, towns = [], set()
        for it in items:
            if (it.get("_cc") == "US" and it.get("_street") and it.get("_state")
                    and same_street(query, it["_street"])):
                town = (it.get("_city") or "").lower()
                if town not in towns:
                    towns.add(town)
                    out.append(it)
        best = max((_street_coverage(query, it["_street"]) for it in out), default=0)
        return [it for it in out
                if _street_coverage(query, it["_street"]) == best][:CENSUS_TOWNS]
    found = streets(photon_items)
    if not found:
        rest = re.sub(r"^\s*\d+[A-Za-z]?\s+", "", query)
        found = streets(_suggest_photon(rest, 5, bias))
    if not found:
        return []
    if len(found) == 1:
        groups = [_census_lookup(num, found[0])]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(found)) as ex:
            groups = list(ex.map(lambda st: _census_lookup(num, st), found))
    out, seen = [], set()
    for item in (it for g in groups for it in g):      # in Photon's (nearest) order
        if item["label"].lower() not in seen:
            seen.add(item["label"].lower())
            out.append(item)
    return out[:limit]


def _census_lookup(num, street):
    """Census matches for house `num` on a Photon `street` item; [] on failure."""
    line = ", ".join(p for p in (f"{num} {street['_street']}", street.get("_city"),
                                 street["_state"]) if p)
    try:
        r = requests.get(CENSUS_URL, params={"address": line,
                                             "benchmark": "Public_AR_Current",
                                             "format": "json"},
                         headers={"User-Agent": USER_AGENT}, timeout=CENSUS_TIMEOUT_S)
        r.raise_for_status()
        matches = r.json()["result"]["addressMatches"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return []
    out = []
    for m in matches:
        try:
            lat, lng = float(m["coordinates"]["y"]), float(m["coordinates"]["x"])
        except (KeyError, TypeError, ValueError):
            continue
        parts = [p.strip() for p in m.get("matchedAddress", "").split(",")]
        city = parts[1].title() if len(parts) > 1 else street.get("_city")
        label = ", ".join(p for p in (f"{num} {street['_street']}", city,
                                      street["_state"], "United States") if p)
        out.append({"label": label, "lat": lat, "lng": lng})
    return out


def _census_direct(query: str, bias=None, limit: int = 3):
    """The Census geocoder asked with the typed address itself — works with no
    Photon at all (it refuses some hosts) whenever a town, state or ZIP is typed.
    With none typed, the state the map is showing (`bias`) is added and it tries
    again. [] for non-addresses or on failure."""
    if not house_number(query) or not street_core(query):
        return []
    out = _census_line(query, limit)
    if not out and bias is not None:
        state = _state_at(bias)
        if state:
            out = _census_line(f"{query}, {state}", limit)
    return out


def _census_line(line: str, limit: int):
    try:
        r = requests.get(CENSUS_URL, params={"address": line,
                                             "benchmark": "Public_AR_Current",
                                             "format": "json"},
                         headers={"User-Agent": USER_AGENT}, timeout=CENSUS_TIMEOUT_S)
        r.raise_for_status()
        matches = r.json()["result"]["addressMatches"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return []
    out = []
    for m in matches[:limit]:
        try:
            lat, lng = float(m["coordinates"]["y"]), float(m["coordinates"]["x"])
        except (KeyError, TypeError, ValueError):
            continue
        parts = [p.strip() for p in m.get("matchedAddress", "").split(",")]
        if len(parts) < 3:
            continue
        label = ", ".join([_nice_case(parts[0]), _nice_case(parts[1]), parts[2],
                           "United States"])
        out.append({"label": label, "lat": lat, "lng": lng})
    return out


def _nice_case(text: str):
    """'1004 W CLARK ST' -> '1004 W Clark St'; '2ND' -> '2nd'; 'NE' stays."""
    def fix(w):
        if re.fullmatch(r"\d+[A-Z]*", w):
            return w.lower()
        return w if w.lower() in _DIRECTIONS and len(w) <= 2 else w.capitalize()
    return " ".join(fix(w) for w in text.split())


_STATE_CACHE: dict = {}       # ~10 km cell -> state code (or None), never changes


def _state_at(bias):
    """US state code at (lat, lng) from the Census, cached per ~10 km cell."""
    cell = (round(bias[0], 1), round(bias[1], 1))
    if cell in _STATE_CACHE:
        return _STATE_CACHE[cell]
    try:
        r = requests.get(CENSUS_STATE_URL, params={
            "x": cell[1], "y": cell[0], "benchmark": "Public_AR_Current",
            "vintage": "Current_Current", "layers": "States", "format": "json"},
            headers={"User-Agent": USER_AGENT}, timeout=CENSUS_TIMEOUT_S)
        r.raise_for_status()
        states = r.json()["result"]["geographies"].get("States") or []
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None                              # not cached: try again next time
    code = states[0].get("STUSAB") if states else None   # None outside the US
    if len(_STATE_CACHE) > 4000:
        _STATE_CACHE.clear()
    _STATE_CACHE[cell] = code
    return code


def _photon_label(props: dict) -> str:
    """Build a concise, geocodable label from a Photon feature's properties."""
    house, street, name = props.get("housenumber"), props.get("street"), props.get("name")
    if street:
        primary = f"{house} {street}" if house else street
    else:
        primary = name
    locality = (props.get("city") or props.get("town") or props.get("village")
                or props.get("district") or props.get("county"))
    parts = [primary, locality, props.get("state"),
             props.get("country") or props.get("countrycode")]
    label = []
    for p in parts:                       # keep order, drop blanks + adjacent dupes
        if p and (not label or label[-1].lower() != p.lower()):
            label.append(p)
    return ", ".join(label)


def _suggest_openmeteo(query: str, count: int):
    """Town/city fallback suggestions from Open-Meteo, ranked by population."""
    name = query.split(",", 1)[0].strip() if "," in query else query
    if len(name) < 2:
        return []
    try:
        r = requests.get(GEOCODE_URL, params={
            "name": name, "count": 20, "language": "en", "format": "json"}, timeout=8)
        r.raise_for_status()
        results = r.json().get("results") or []
    except (requests.RequestException, ValueError):
        return []
    nlow = name.lower()
    results.sort(key=lambda t: (
        not str(t.get("name", "")).lower().startswith(nlow),   # prefix matches first
        -(t.get("population") or 0),                            # then most populous
    ))
    out = []
    for top in results:
        label = ", ".join(
            p for p in (top.get("name"), top.get("admin1"), top.get("country_code")) if p
        )
        if label and "latitude" in top and "longitude" in top:
            out.append({"label": label, "lat": top["latitude"], "lng": top["longitude"]})
        if len(out) >= count:
            break
    return out


def _geocode_nominatim(place: str):
    """Street-address geocoding via OSM Nominatim (no key; handles house numbers).

    Nominatim's usage policy asks for a real User-Agent and modest volume — one
    call per plan is well within that. Builds a short label from the address parts
    instead of Nominatim's very long display_name.
    """
    r = requests.get(
        NOMINATIM_URL,
        params={"q": place, "format": "jsonv2", "limit": 1, "addressdetails": 1},
        headers={"User-Agent": USER_AGENT}, timeout=20,
    )
    r.raise_for_status()
    results = r.json()
    if not results:
        raise ValueError(f"Could not find a location matching {place!r}")
    top = results[0]
    addr = top.get("address", {})
    town = (addr.get("city") or addr.get("town") or addr.get("village")
            or addr.get("hamlet") or addr.get("suburb"))
    house = " ".join(x for x in (addr.get("house_number"), addr.get("road")) if x)
    label = ", ".join(p for p in (
        house or None, town, addr.get("state"),
        (addr.get("country_code") or "").upper() or None) if p)
    return float(top["lat"]), float(top["lon"]), label or top.get("display_name", place)

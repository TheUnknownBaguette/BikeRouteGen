"""Wind exposure: how open the land around each stretch of road is.

A headwind on open farmland is the full forecast wind; the same headwind on a street
lined with houses, or through woods, is a fraction of it at rider height. Riders use
that (headwind legs through town or trees, open country saved for the tailwind), so the
wind score weights each stretch's headwind / tailwind by its exposure.

Land cover comes from the Impact Observatory / Esri 10 m Sentinel-2 land-cover map
(global, yearly, CC BY 4.0), served keyless as one image for the ride's area by Esri's
ImageServer `exportImage`: about 0.7 s for a 50 km box. Each pixel's class is turned
into "how much it shelters" (built-up and trees fully, grass and scrub a little), the
result is averaged over SHELTER_RADIUS_M (wind is slowed by what's upwind nearby, not
just under the wheel), and `ExposureMap.factor` turns that into a multiplier on the
wind: 1.0 in the open, down to EXPOSURE_MIN when fully sheltered. The floor keeps wind
counting in town too.

Anything missing (the fetch failed, a point outside the box) is 1.0: today's scoring.

The same image also says where the open country is (`ExposureMap.country_share`): how
much of a route has little built-up land within TOWN_RADIUS_M. The scorer rewards it and
the planner aims a few candidates at it, so a ride from a suburb gets out to the farm
(or forest) roads instead of circling the subdivisions.
"""
from __future__ import annotations

import io
import json
import logging
import math
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future

import requests

from .geometry import _haversine_km

_log = logging.getLogger(__name__)

LC_URL = ("https://ic.imagery1.arcgis.com/arcgis/rest/services/"
          "Sentinel2_10m_LandCover/ImageServer/exportImage")
LC_YEAR = 2024                      # the map's year (a full year of imagery)
LC_TIMEOUT_S = 12
ATTRIBUTION = "Land cover: Impact Observatory, Microsoft, Esri (CC BY 4.0)"

# Land-cover class -> shelter (0 open .. 255 fully sheltered). Classes: 1 water,
# 2 trees, 4 flooded vegetation, 5 crops, 7 built area, 8 bare ground, 9 snow/ice,
# 10 clouds (no data), 11 rangeland (grass / scrub; in towns, parks and lawns).
SHELTER_BY_CLASS = {2: 255, 7: 255, 4: 128, 11: 51}

EXPOSURE_MIN = 0.6           # wind multiplier when fully sheltered (town / woods)
SHELTER_RADIUS_M = 200       # what's within this distance shelters a stretch
# Open country: built-up share of the land within TOWN_RADIUS_M. Up to COUNTRY_FULL is
# country (farmsteads, a hamlet), from COUNTRY_NONE up is town, in between counts partly.
# Open water counts as built: a lake isn't riding country, and nothing should aim at it.
TOWN_RADIUS_M = 500
TOWN_PIXEL_M = 100
COUNTRY_FULL, COUNTRY_NONE = 0.2, 0.6
NOT_COUNTRY = (1, 7)          # water, built area

PIXEL_M = 30                 # wanted pixel size (the map is 10 m; 30 m is plenty)
MAX_PX = 2000                # image side cap (bigger areas get coarser pixels)
REACH_MIN_KM, REACH_MAX_KM = 6.0, 60.0

_CACHE_MAX = 8               # maps kept (each <= 4 MB)
_cache: "OrderedDict[tuple, ExposureMap]" = OrderedDict()
_inflight: dict = {}
_lock = threading.Lock()
_warned_at = 0.0


class ExposureMap:
    """Shelter over a lat/lng box: `factor(lat, lng)` -> wind multiplier."""

    def __init__(self, south, west, north, east, width, height, shelter: bytes,
                 town=None):
        self.south, self.west, self.north, self.east = south, west, north, east
        self.width, self.height = width, height
        self._shelter = shelter          # row-major, row 0 = north edge, 0..255
        # (width, height, built-up share bytes), coarser, same layout; None when the
        # map only carries shelter
        self._town = town

    def covers(self, south, west, north, east) -> bool:
        return (self.south <= south and self.west <= west
                and self.north >= north and self.east >= east)

    def shelter(self, lat, lng):
        """0 (open) .. 1 (fully sheltered), or None outside the box."""
        if not (self.south <= lat < self.north and self.west <= lng < self.east):
            return None
        x = int((lng - self.west) / (self.east - self.west) * self.width)
        y = int((self.north - lat) / (self.north - self.south) * self.height)
        return self._shelter[y * self.width + x] / 255.0

    def factor(self, lat, lng) -> float:
        s = self.shelter(lat, lng)
        return 1.0 if s is None else 1.0 - (1.0 - EXPOSURE_MIN) * s

    def country(self, lat, lng):
        """1 in open country .. 0 in town, or None when unknown."""
        if self._town is None or not (self.south <= lat < self.north
                                      and self.west <= lng < self.east):
            return None
        w, h, built = self._town
        x = int((lng - self.west) / (self.east - self.west) * w)
        y = min(h - 1, int((self.north - lat) / (self.north - self.south) * h))
        b = built[y * w + x] / 255.0
        return min(1.0, max(0.0, (COUNTRY_NONE - b) / (COUNTRY_NONE - COUNTRY_FULL)))

    def country_share(self, coords, step_km=0.25) -> float:
        """Share of the line's length in open country (unknown stretches count 0)."""
        total = got = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            n = max(1, math.ceil(d / step_km))
            for i in range(n):
                f = (i + 0.5) / n
                got += (d / n) * (self.country(a[0] + (b[0] - a[0]) * f,
                                               a[1] + (b[1] - a[1]) * f) or 0.0)
            total += d
        return got / total if total else 0.0


def reach_km(target_km: float) -> float:
    """How far from the start the ride's routes can go (an out-and-back reaches
    half its length; staging and corner nudges a little more)."""
    return max(REACH_MIN_KM, min(REACH_MAX_KM, target_km * 0.5 + 3.0))


def _box(lat, lng, reach):
    dlat = reach / 111.0
    dlng = reach / (111.0 * max(0.2, math.cos(math.radians(lat))))
    return lat - dlat, lng - dlng, lat + dlat, lng + dlng


def _fetch(south, west, north, east, side_km) -> ExposureMap | None:
    from PIL import Image, ImageFilter
    px = max(64, min(MAX_PX, int(side_km * 1000 / PIXEL_M)))
    year0 = int(time.mktime((LC_YEAR, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)
    year1 = int(time.mktime((LC_YEAR, 12, 31, 23, 59, 59, 0, 0, 0)) * 1000)
    params = {
        "bbox": f"{west},{south},{east},{north}", "bboxSR": 4326, "imageSR": 4326,
        "size": f"{px},{px}", "format": "png", "pixelType": "U8",
        "renderingRule": json.dumps({"rasterFunction": "None"}),
        "time": f"{year0},{year1}", "f": "image",
    }
    resp = requests.get(LC_URL, params=params, timeout=LC_TIMEOUT_S,
                        headers={"User-Agent": "windroute (bike route planner)"})
    resp.raise_for_status()
    if not resp.headers.get("content-type", "").startswith("image/"):
        raise ValueError(f"land cover: not an image ({resp.text[:120]!r})")
    img = Image.open(io.BytesIO(resp.content), formats=["PNG"])
    if img.mode != "L":
        img = img.convert("L")
    lut = [SHELTER_BY_CLASS.get(v, 0) for v in range(256)]
    mask = img.point(lut)
    pixel_m = side_km * 1000 / img.width
    radius = max(1, round(SHELTER_RADIUS_M / pixel_m))
    blurred = mask.filter(ImageFilter.BoxBlur(radius))
    return ExposureMap(south, west, north, east, img.width, img.height, blurred.tobytes(),
                       town=_town_layer(img, side_km))


def _town_layer(img, side_km):
    """Built-up (and water) share within TOWN_RADIUS_M, on a coarse grid."""
    from PIL import Image, ImageFilter
    px = max(16, min(img.width, int(side_km * 1000 / TOWN_PIXEL_M)))
    radius = max(1, round(TOWN_RADIUS_M / (side_km * 1000 / px)))
    mask = img.point([255 if v in NOT_COUNTRY else 0 for v in range(256)])
    small = mask.resize((px, px), Image.Resampling.BOX)
    return px, px, small.filter(ImageFilter.BoxBlur(radius)).tobytes()


def exposure_for(lat: float, lng: float, target_km: float) -> ExposureMap | None:
    """The exposure map around a start, for a ride of `target_km`. Cached (land cover
    barely changes), and a fetch already under way for the same area is joined.
    None when the land-cover service can't be reached: callers then score as before."""
    global _warned_at
    reach = reach_km(target_km)
    reach = math.ceil(reach / 5.0) * 5.0                  # fewer distinct boxes
    box = _box(lat, lng, reach)
    key = (round(lat, 2), round(lng, 2), reach)
    with _lock:
        for k, m in _cache.items():
            if m.covers(*_box(lat, lng, reach_km(target_km))):
                _cache.move_to_end(k)
                return m
        fut = _inflight.get(key)
        mine = fut is None
        if mine:
            fut = _inflight[key] = Future()
    if not mine:
        try:
            return fut.result(timeout=LC_TIMEOUT_S + 2)
        except Exception:
            return None
    result = None
    try:
        result = _fetch(*box, side_km=2 * reach)
    except Exception as exc:                  # a flaky source must not sink a plan
        if time.time() - _warned_at > 60:
            _warned_at = time.time()
            _log.warning("land cover (wind exposure) unavailable: %s", exc)
    finally:
        with _lock:
            if result is not None:
                _cache[key] = result
                while len(_cache) > _CACHE_MAX:
                    _cache.popitem(last=False)
            _inflight.pop(key, None)
        fut.set_result(result)
    return result


def clear_cache():
    with _lock:
        _cache.clear()

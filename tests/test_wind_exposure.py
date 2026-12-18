"""Wind exposure: land cover weights the wind (town / woods shelter you). Offline."""
import io
import math
from dataclasses import replace

from PIL import Image

from windroute import exposure, planner, scoring
from windroute.geometry import _destination
from windroute.models import Candidate, Wind, WindField

START = (40.10, -88.30)
NORTH_15 = WindField(points=[START], hours=[0.0, 6.0],
                     u=[[0.0, 0.0]], v=[[15.0, 15.0]])          # 15 mph from the north


def _half_sheltered(west_sheltered=True, size=100):
    """A map around START whose west half is town (fully sheltered), east half open."""
    row = bytes([255 if (x < size // 2) == west_sheltered else 0 for x in range(size)])
    return exposure.ExposureMap(START[0] - 0.3, START[1] - 0.3, START[0] + 0.3,
                                START[1] + 0.3, size, size, row * size)


def _loop_north_on_the_west():
    """North 10 km on a road west of the line, east, south 10 km in the open, back."""
    west = _destination(*START, 270, 2)
    east = _destination(*START, 90, 2)
    pts = [west]
    for side, (brg, km) in enumerate([(0, 10), (90, 4), (180, 10), (270, 4)]):
        p = pts[-1]
        pts += [_destination(*p, brg, km * i / 10) for i in range(1, 11)]
    assert abs(pts[-1][0] - west[0]) < 1e-3 and east       # closed
    return pts


def test_factor_and_edges():
    m = _half_sheltered()
    assert m.factor(START[0], START[1] - 0.2) == exposure.EXPOSURE_MIN      # in town
    assert m.factor(START[0], START[1] + 0.2) == 1.0                         # open
    assert m.factor(START[0] + 1.0, START[1]) == 1.0                         # off the map


def test_no_exposure_scores_exactly_as_before():
    loop = _loop_north_on_the_west()
    plain = scoring.timed_wind_score(loop, NORTH_15, 17)
    assert scoring.timed_wind_score(loop, NORTH_15, 17, exposure=None) == plain
    open_map = exposure.ExposureMap(39, -89, 41, -87, 4, 4, bytes(16))      # all open
    assert scoring.timed_wind_score(loop, NORTH_15, 17, exposure=open_map) == plain


def test_headwind_in_town_tailwind_in_the_open_scores_higher():
    loop = _loop_north_on_the_west()          # into the north wind on the town side
    back = loop[::-1]                         # same roads, into the wind in the open
    town_west = _half_sheltered(True)
    before_a = scoring.timed_wind_score(loop, NORTH_15, 17)[0]
    before_b = scoring.timed_wind_score(back, NORTH_15, 17)[0]
    after_a, out_mph, back_mph, _ = scoring.timed_wind_score(loop, NORTH_15, 17,
                                                             exposure=town_west)
    after_b = scoring.timed_wind_score(back, NORTH_15, 17, exposure=town_west)[0]
    assert after_a > before_a                 # sheltered headwind, full tailwind home
    assert after_b < before_b                 # full headwind out, sheltered tailwind
    plain = scoring.timed_wind_score(loop, NORTH_15, 17)
    assert (out_mph, back_mph) == plain[1:3]  # the mph shown stay the forecast's


def test_evaluate_uses_the_map_on_the_wind_and_steady_wind_too():
    loop = _loop_north_on_the_west()

    def cand():
        return Candidate(coords=loop, distance_km=28.0, ascent_m=0, paved_frac=1.0,
                         unpaved_frac=0.0)
    steady = Wind(0, 15, 15, "2026-12-17T08:00")
    a, b = cand(), cand()
    scoring.evaluate([a], steady, "road", 28, 5)
    scoring.evaluate([b], replace(steady, exposure=_half_sheltered()), "road", 28, 5)
    assert b.wind_score > a.wind_score
    c = cand()
    scoring.evaluate([c], replace(steady, field=NORTH_15, exposure=_half_sheltered()),
                     "road", 28, 5)
    assert math.isclose(c.wind_score, b.wind_score, abs_tol=0.05)


class _Resp:
    def __init__(self, content, ctype="image/png"):
        self.content, self.headers, self.text = content, {"content-type": ctype}, ""

    def raise_for_status(self):
        pass


def _png(size, west_class, east_class):
    img = Image.new("L", (size, size))
    img.putdata([west_class if x < size // 2 else east_class
                 for _ in range(size) for x in range(size)])
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_fetch_classes_cache_and_failure(monkeypatch):
    exposure.clear_cache()
    calls = []

    def get(url, params=None, **k):
        calls.append(params)
        side = int(params["size"].split(",")[0])
        return _Resp(_png(side, 7, 5))          # west built-up, east crops
    monkeypatch.setattr(exposure.requests, "get", get)
    m = exposure.exposure_for(*START, 30)
    assert m is not None and len(calls) == 1
    assert '"None"' in calls[0]["renderingRule"]                         # raw classes
    assert m.factor(START[0], START[1] - 0.15) == exposure.EXPOSURE_MIN  # town
    assert m.factor(START[0], START[1] + 0.15) == 1.0                    # crops
    assert exposure.exposure_for(START[0] + 0.01, START[1], 25) is m     # covered: cached
    assert len(calls) == 1

    exposure.clear_cache()
    monkeypatch.setattr(exposure.requests, "get",
                        lambda *a, **k: _Resp(b"<html>busy</html>", "text/html"))
    assert exposure.exposure_for(*START, 30) is None


def test_planner_attaches_a_copy_or_notes_the_miss():
    from concurrent.futures import Future
    wind = Wind(0, 15, 15, "2026-12-17T08:00")
    ok, bad = Future(), Future()
    ok.set_result(_half_sheltered())
    bad.set_result(None)
    notes = []
    got = planner._with_exposure(wind, ok, notes)
    assert got is not wind and got.exposure is not None and wind.exposure is None
    assert notes == []
    assert planner._with_exposure(wind, bad, notes) is wind
    assert notes and "land cover unavailable" in notes[0]

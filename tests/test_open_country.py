"""Open country: routes earn a bonus for leaving town, and some are aimed there. Offline."""
import io
from dataclasses import replace

import pytest
from PIL import Image

from windroute import exposure, routing, scoring
from windroute.geometry import _bearing, _haversine_km
from windroute.models import Candidate, Wind

LAT, LNG = 41.5, -88.0
WEST_WIND = Wind(270, 12, 12, "")


def _map(kind):
    """100 x 100 map, 0.6 deg a side, centred on the start. kind(x, y) -> 'town' or
    'country'; y counts down from the north edge."""
    built = bytearray(10000)
    for y in range(100):
        for x in range(100):
            k = kind(x, y)
            built[y * 100 + x] = 255 if k == "town" else 0
    return exposure.ExposureMap(LAT - 0.3, LNG - 0.3, LAT + 0.3, LNG + 0.3, 1, 1, bytes(1),
                                town=(100, 100, bytes(built)))


SOUTH_OPEN = _map(lambda x, y: "country" if y > 55 else "town")


def _line(dlat):
    return [(LAT, LNG), (LAT + dlat, LNG)]


def test_country_share_reads_the_map_along_the_line():
    assert SOUTH_OPEN.country_share(_line(0.2)) == 0.0
    assert SOUTH_OPEN.country_share(_line(-0.2)) == pytest.approx(0.83, abs=0.04)
    assert SOUTH_OPEN.country_share([(10, 10), (10.1, 10)]) == 0.0      # off the map
    shelter_only = exposure.ExposureMap(41, -89, 42, -87, 1, 1, bytes(1))
    assert shelter_only.country_share(_line(-0.2)) == 0.0


def test_aim_goes_to_the_open_side_only_when_it_helps():
    aim = lambda m, wind_from: scoring.country_aim_bearing(m, LAT, LNG, 48, wind_from)
    assert abs(aim(SOUTH_OPEN, 270) - 180) <= 45            # crosswind to the country
    assert aim(SOUTH_OPEN, 180) is None                     # the wind already goes there
    assert aim(_map(lambda x, y: "town"), 270) is None      # nowhere to escape to
    assert aim(_map(lambda x, y: "country"), 270) is None   # already out there


def test_country_breaks_ties_and_the_weight_turns_it_off():
    def cands():
        return [Candidate(coords=_line(d) + [(LAT, LNG)], distance_km=48, ascent_m=0,
                          unpaved_frac=0, paved_frac=1, shape="out-and-back")
                for d in (0.2, -0.2)]
    wind = replace(WEST_WIND, exposure=SOUTH_OPEN)
    best = scoring.evaluate(cands(), wind, "road", 48)
    assert best[0].coords[1][0] < LAT and best[0].country_frac > 0.7
    assert any("open country" in r for r in scoring._option_reasons(best[0], wind, "road"))
    off = scoring.evaluate(cands(), wind, "road", 48,
                           weights=replace(scoring.weights_for(None), w_country=0.0))
    assert best[0].total_score - off[-1].total_score == pytest.approx(
        scoring.W_COUNTRY * best[0].country_frac, abs=0.01)


def test_a_clearly_better_wind_line_beats_open_country():
    # Joliet, 2026-12-22: 41% more country had outranked 0.7 more wind score
    assert scoring.W_COUNTRY * 0.41 < scoring.weights_for(None).w_wind * 0.7 / 4


def _aims(monkeypatch, **kw):
    """[(shape, bearing)] generate_candidates asks for."""
    got = []

    def fake(shape):
        def make(api_key, profile, lat, lng, target_km, bearing, *a, **k):
            got.append((shape, bearing))
            return shape
        return make
    monkeypatch.setattr(routing, "_make_polygon_loop", fake("loop"))
    monkeypatch.setattr(routing, "_make_lollipop", fake("lollipop"))
    monkeypatch.setattr(routing, "_make_rectangle", fake("rectangle"))
    routing.generate_candidates(LAT, LNG, 48, "road", "k", n=10, workers=1,
                                shapes=("loop", "lollipop", "rectangle"),
                                into_wind_bearing=270, **kw)
    return got


def test_country_candidates_never_replace_the_ones_near_the_wind(monkeypatch):
    before = _aims(monkeypatch)
    after = _aims(monkeypatch, country_bearing=180)
    near = [a for a in before if abs(a[1] - 270) <= 30]
    assert len(before) == 10 and len(after) == 12
    assert all(a in after for a in near)
    assert sorted(s for s, b in after if b == 180) == ["lollipop", "loop", "rectangle"]


def test_town_layers_from_the_land_cover_image():
    img = Image.new("L", (400, 400), 7)
    img.paste(5, (0, 200, 400, 400))                         # crops in the south half
    w, h, built = exposure._town_layer(img, side_km=12)
    assert len(built) == w * h and built[0] == 255 and built[-1] == 0


def test_open_water_is_not_country():
    lake = Image.new("L", (400, 400), 1)
    assert min(exposure._town_layer(lake, side_km=12)[2]) == 255


def _cand(dlat, dlng, score, country, traffic=0.0):
    c = Candidate(coords=[(LAT, LNG), (LAT + dlat, LNG + dlng), (LAT, LNG)],
                  distance_km=48, ascent_m=0, unpaved_frac=0, paved_frac=1, shape="loop")
    c.total_score, c.country_frac, c.busy_frac = score, country, traffic
    return c


def test_a_way_out_of_town_is_offered_but_not_down_a_highway():
    pick = _cand(0, -0.2, 0.7, 0.10)
    highway = _cand(-0.2, -0.1, 0.1, 0.60, traffic=0.38)
    farm = _cand(-0.2, 0.05, 0.5, 0.45)
    opts = scoring.select_route_options([pick, farm, highway], WEST_WIND, "road", 48)
    assert opts[1].candidate is farm and opts[1].headline == "More open country"
    assert "45% in open country" in opts[1].reasons[0]


def test_an_option_offered_for_its_roads_needs_wind_near_the_picks():
    def headlines(wind_score):
        pick, farm = _cand(0, -0.2, 0.7, 0.10), _cand(-0.2, 0.05, 0.5, 0.45)
        pick.wind_score, farm.wind_score = 0.9, wind_score
        return [o.headline for o in
                scoring.select_route_options([pick, farm], WEST_WIND, "road", 48)]
    assert "More open country" in headlines(0.6)
    assert "More open country" not in headlines(-0.5)       # headwind home

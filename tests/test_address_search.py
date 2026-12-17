"""House numbers OSM lacks: street matching + the US Census fallback. Offline."""
import sys

import windroute.geocode  # noqa: F401

geocode = sys.modules["windroute.geocode"]

CLARK = {"label": "West Clark Street, Urbana, Illinois, United States",
         "lat": 40.11, "lng": -88.22, "_street": "West Clark Street",
         "_city": "Urbana", "_state": "Illinois", "_cc": "US"}
MAIN_1004 = {"label": "1004 West Main Street, Urbana, Illinois, United States",
             "lat": 40.112, "lng": -88.225, "_street": "West Main Street",
             "_city": "Urbana", "_state": "Illinois", "_cc": "US"}
CENSUS_HIT = {"result": {"addressMatches": [{
    "matchedAddress": "1004 W CLARK ST, URBANA, IL, 61801",
    "coordinates": {"x": -88.2201, "y": 40.1105}}]}}


class _Resp:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def _setup(monkeypatch, photon_items, census=CENSUS_HIT):
    """Photon returns `photon_items`; the street-based Census lookup answers
    `census`. The direct (typed-text) Census lookup is recorded as ("direct", q)
    and finds nothing, unless a test swaps it."""
    sent = []
    monkeypatch.setattr(geocode, "_suggest_photon", lambda q, c, bias=None: list(photon_items))
    monkeypatch.setattr(geocode, "_census_direct",
                        lambda q, bias=None: sent.append(("direct", q)) or [])
    monkeypatch.setattr(geocode, "_suggest_openmeteo",
                        lambda q, c: sent.append("openmeteo") or [])

    def get(url, params=None, **k):
        sent.append(params["address"])
        return _Resp(census)
    monkeypatch.setattr(geocode.requests, "get", get)
    geocode._SUGGEST_CACHE.clear()
    return sent


def test_street_matching():
    assert geocode.street_core("1004 W Clark St Urbana") == "clark"
    assert geocode.street_core("1004 W") is None
    assert geocode.exact_address("1004 W Clark St", "1004 West Clark Street, Urbana")
    assert not geocode.exact_address("1004 W Clark St", MAIN_1004["label"])
    assert geocode.same_street("1004 W Cla", "West Clark Street")      # mid-typing


def test_suggest_puts_census_address_first(monkeypatch):
    sent = _setup(monkeypatch, [MAIN_1004, CLARK])
    out = geocode.suggest_places("1004 W Clark St Urbana")
    assert sent == ["1004 West Clark Street, Urbana, Illinois"]
    assert out[0] == {"label": "1004 West Clark Street, Urbana, Illinois, United States",
                      "lat": 40.1105, "lng": -88.2201}
    assert all(not k.startswith("_") for it in out for k in it)        # internals stripped
    assert len(out) == 3


def test_no_census_call_when_osm_has_the_number(monkeypatch):
    hit = dict(CLARK, label="1004 West Clark Street, Urbana, Illinois, United States")
    sent = _setup(monkeypatch, [hit])
    assert geocode.suggest_places("1004 W Clark St")[0]["label"].startswith("1004 West Clark")
    assert sent == []


def test_outside_us_or_no_street_skips_census(monkeypatch):
    sent = _setup(monkeypatch, [dict(CLARK, _cc="CA")])
    geocode.suggest_places("1004 W Clark St")
    sent2 = _setup(monkeypatch, [CLARK])
    geocode.suggest_places("1004 W")                                   # no street word yet
    # no street-based lookup; only the direct one (which itself skips non-US / no street)
    assert sent == [("direct", "1004 W Clark St")]
    assert sent2 == [("direct", "1004 W")]


def test_address_never_falls_back_to_town_search(monkeypatch):
    sent = _setup(monkeypatch, [])
    assert geocode.suggest_places("1004 W Clark St") == []
    assert sent == [("direct", "1004 W Clark St")]                    # no town search


def test_town_query_still_uses_town_fallback(monkeypatch):
    sent = _setup(monkeypatch, [])
    geocode.suggest_places("Mokena")
    assert sent == ["openmeteo"]


def test_typed_address_uses_census_not_another_street(monkeypatch):
    _setup(monkeypatch, [MAIN_1004, CLARK])
    monkeypatch.setattr(geocode, "_geocode_nominatim",
                        lambda p: (_ for _ in ()).throw(ValueError("x")))
    lat, lng, label = geocode.geocode("1004 W Clark St Urbana")
    assert (lat, lng) == (40.1105, -88.2201) and label.startswith("1004 West Clark")


def test_census_failure_falls_back_to_the_street(monkeypatch):
    _setup(monkeypatch, [MAIN_1004, CLARK], census={"result": {"addressMatches": []}})
    monkeypatch.setattr(geocode, "_geocode_nominatim",
                        lambda p: (_ for _ in ()).throw(ValueError("x")))
    lat, lng, label = geocode.geocode("1004 W Clark St Urbana")
    assert label == CLARK["label"]                 # the right street, not 1004 W Main


def test_street_looked_up_alone_when_address_search_misses_it(monkeypatch):
    sent = _setup(monkeypatch, [])
    asked = []

    def photon(q, c, bias=None):
        asked.append((q, bias))
        return [CLARK] if q == "W Clark St" else [MAIN_1004]
    monkeypatch.setattr(geocode, "_suggest_photon", photon)
    out = geocode.suggest_places("1004 W Clark St", near=(40.11, -88.24))
    assert asked == [("1004 W Clark St", (40.1, -88.2)), ("W Clark St", (40.1, -88.2))]
    assert sent == ["1004 West Clark Street, Urbana, Illinois"]
    assert out[0]["label"].startswith("1004 West Clark Street")


def test_street_in_two_towns_offers_both(monkeypatch):
    champ = dict(CLARK, _city="Champaign",
                 label="West Clark Street, Champaign, Illinois, United States")
    sent = _setup(monkeypatch, [CLARK, champ, dict(CLARK, lat=40.2)])   # 2 towns, 3 hits
    by_town = {"Urbana": CENSUS_HIT, "Champaign": {"result": {"addressMatches": [{
        "matchedAddress": "1004 W CLARK ST, CHAMPAIGN, IL, 61821",
        "coordinates": {"x": -88.26, "y": 40.115}}]}}}

    def get(url, params=None, **k):
        sent.append(params["address"])
        return _Resp(by_town[params["address"].split(", ")[1]])
    monkeypatch.setattr(geocode.requests, "get", get)
    out = geocode.suggest_places("1004 W Clark St")
    assert sorted(sent) == ["1004 West Clark Street, Champaign, Illinois",
                            "1004 West Clark Street, Urbana, Illinois"]
    assert [o["label"].split(", ")[1] for o in out[:2]] == ["Urbana", "Champaign"]


# ------------------------------------------------- Census with the typed text (no Photon)
DIAMOND = {"result": {"addressMatches": [{
    "matchedAddress": "7 DIAMOND POINT LN, NEW BUFFALO, MI, 49117",
    "coordinates": {"x": -86.75, "y": 41.79}}]}}


def _census_by_line(monkeypatch, answers, state="MI"):
    asked = []

    def get(url, params=None, **k):
        if url == geocode.CENSUS_STATE_URL:
            asked.append(("state", params["y"], params["x"]))
            return _Resp({"result": {"geographies": {"States": [{"STUSAB": state}]}}})
        asked.append(params["address"])
        return _Resp(answers.get(params["address"], {"result": {"addressMatches": []}}))
    monkeypatch.setattr(geocode.requests, "get", get)
    geocode._STATE_CACHE.clear()
    return asked


def test_direct_census_with_town_typed(monkeypatch):
    asked = _census_by_line(monkeypatch, {"7 diamond point lane new buffalo mi": DIAMOND})
    out = geocode._census_direct("7 diamond point lane new buffalo mi", (41.8, -86.7))
    assert asked == ["7 diamond point lane new buffalo mi"]          # no state lookup
    assert out == [{"label": "7 Diamond Point Ln, New Buffalo, MI, United States",
                    "lat": 41.79, "lng": -86.75}]


def test_direct_census_adds_the_maps_state_when_no_town_typed(monkeypatch):
    asked = _census_by_line(monkeypatch, {"7 Diamond Point Lane, MI": DIAMOND})
    out = geocode._census_direct("7 Diamond Point Lane", (41.8, -86.7))
    geocode._census_direct("7 Diamond Point Lane", (41.8, -86.7))     # state now cached
    assert asked == ["7 Diamond Point Lane", ("state", 41.8, -86.7),
                     "7 Diamond Point Lane, MI",
                     "7 Diamond Point Lane", "7 Diamond Point Lane, MI"]
    assert out[0]["label"].startswith("7 Diamond Point Ln, New Buffalo")


def test_suggest_works_when_photon_is_down(monkeypatch):
    monkeypatch.setattr(geocode, "_suggest_photon", lambda q, c, bias=None: [])
    _census_by_line(monkeypatch, {"7 diamond point lane new buffalo mi": DIAMOND})
    geocode._SUGGEST_CACHE.clear()
    out = geocode.suggest_places("7 diamond point lane new buffalo mi")
    assert [o["label"] for o in out] == ["7 Diamond Point Ln, New Buffalo, MI, United States"]


def test_closest_street_name_wins():
    assert geocode._street_coverage("7 diamond point lane", "Diamond Point Lane") == 2
    assert geocode._street_coverage("7 diamond point lane", "Diamond Lane") == 1
    assert geocode._nice_case("1004 W CLARK ST") == "1004 W Clark St"
    assert geocode._nice_case("12 2ND AVE NE") == "12 2nd Ave NE"


def test_near_miss_street_is_not_looked_up(monkeypatch):
    point = {"label": "Diamond Point Lane, New Buffalo, Michigan, United States",
             "lat": 41.79, "lng": -86.75, "_street": "Diamond Point Lane",
             "_city": "New Buffalo", "_state": "Michigan", "_cc": "US"}
    lane = dict(point, _street="Diamond Lane", _city="New Buffalo Township",
                label="Diamond Lane, New Buffalo Township, Michigan, United States")
    sent = _setup(monkeypatch, [point, lane], census=DIAMOND)
    geocode.suggest_places("7 diamond point lane new buffalo mi")
    assert sent == ["7 Diamond Point Lane, New Buffalo, Michigan"]

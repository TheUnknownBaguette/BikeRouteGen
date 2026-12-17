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
    sent = []
    monkeypatch.setattr(geocode, "_suggest_photon", lambda q, c, bias=None: list(photon_items))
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
    assert sent == [] and sent2 == []


def test_address_never_falls_back_to_town_search(monkeypatch):
    sent = _setup(monkeypatch, [])
    assert geocode.suggest_places("1004 W Clark St") == []
    assert "openmeteo" not in sent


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

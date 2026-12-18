"""Offline tests for the Esri step of geocode() / suggest_places (Esri stubbed)."""
import sys

import windroute.geocode  # noqa: F401  (the package re-exports a geocode() function)

geocode = sys.modules["windroute.geocode"]

WACKER = {"label": "233 S Wacker Dr, Chicago, Illinois, 60606", "lat": 41.8787,
          "lng": -87.6359, "_score": 100.0, "_type": "PointAddress"}


def _esri(monkeypatch, answer):
    asked = []
    monkeypatch.setattr(geocode, "_esri_find",
                        lambda text, bias=None, count=3: asked.append((text, bias)) or list(answer))
    return asked


def test_exact_address_comes_from_esri_first(monkeypatch):
    asked = _esri(monkeypatch, [WACKER])
    monkeypatch.setattr(geocode, "_suggest_photon",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no Photon")))
    assert geocode.geocode("233 s wacker dr", near=(41.881, -87.632)) == (
        41.8787, -87.6359, WACKER["label"])
    assert asked == [("233 s wacker dr", (41.88, -87.63))]


def test_other_house_number_is_not_taken(monkeypatch):
    _esri(monkeypatch, [dict(WACKER, label="235 S Wacker Dr, Chicago, Illinois, 60606")])
    monkeypatch.setattr(geocode, "_suggest_photon", lambda *a, **k: [])
    monkeypatch.setattr(geocode, "_census_direct", lambda *a, **k: [])
    monkeypatch.setattr(geocode, "_geocode_nominatim",
                        lambda p: (_ for _ in ()).throw(ValueError("none")))
    try:
        geocode.geocode("233 s wacker dr")
    except ValueError:
        pass                                        # falls through to "not found"
    else:
        raise AssertionError("took a different house number")


def test_weak_or_street_only_match_falls_through(monkeypatch):
    for weak in (dict(WACKER, _score=70.0), dict(WACKER, _type="StreetName")):
        _esri(monkeypatch, [weak])
        assert geocode._esri_best("233 s wacker dr") is None


def test_town_from_esri(monkeypatch):
    _esri(monkeypatch, [{"label": "Mokena, Illinois", "lat": 41.53, "lng": -87.88,
                         "_score": 100.0, "_type": "Locality"}])
    assert geocode.geocode("mokena")[2] == "Mokena, Illinois"


def test_suggest_adds_esri_exact_before_census(monkeypatch):
    _esri(monkeypatch, [WACKER])
    monkeypatch.setattr(geocode, "_suggest_photon", lambda *a, **k: [])
    monkeypatch.setattr(geocode, "_census_direct",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no Census")))
    geocode._SUGGEST_CACHE.clear()
    try:
        out = geocode.suggest_places("233 S Wacker Dr")
    finally:
        geocode._SUGGEST_CACHE.clear()
    assert out == [{"label": WACKER["label"], "lat": 41.8787, "lng": -87.6359}]

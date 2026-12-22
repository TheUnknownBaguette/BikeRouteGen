"""Offline tests: map lookups (roads, tiles, cafes) come back from the store after a
deploy instead of asking the free map servers again."""
import time

import pytest

from tests import fake_store
from tests.test_effort_roads import _at
from windroute import cafes, routing, store, surface


@pytest.fixture
def fake(monkeypatch):
    _forget()
    yield fake_store.install(monkeypatch)
    _forget()


def _forget():
    """What a deploy wipes."""
    surface.clear_hazard_cache()
    surface.clear_service_cache()
    surface.clear_fast_cache()
    cafes._cache.clear()


def _osm(monkeypatch, elements):
    calls = []
    monkeypatch.setattr(surface, "overpass_json",
                        lambda q, *a, **k: calls.append(q) or elements)
    return calls


def _way(tags, *km, wid=7):
    return {"type": "way", "id": wid, "tags": tags,
            "geometry": [{"lat": _at(k)[0], "lon": _at(k)[1]} for k in km]}


RUN = [_at(k / 10) for k in range(30)]


def test_stop_sign_tiles(fake, monkeypatch):
    la, lo = _at(1)
    calls = _osm(monkeypatch, [
        {"type": "node", "lat": la, "lon": lo, "tags": {"highway": "stop"}},
        _way({"highway": "tertiary", "surface": "gravel"}, 1, 2)])
    before = surface.hazards_for([RUN])
    fake.commands.clear()
    _forget()
    after = surface.hazards_for([RUN])
    assert len(calls) == 1 and [c[0] for c in fake.commands] == ["MGET"]
    assert [q[2] for q in after.on(_at(.95), _at(1.05))] == ["stop sign"]
    assert after.rough(_at(1.4), _at(1.5)) and not after.rough(_at(2.5), _at(2.6))
    assert after.covers(_at(2.9)) == before.covers(_at(2.9)) is True
    # a longer ride only asks for the tiles that are new
    surface.hazards_for([RUN + [_at(k / 10) for k in range(30, 60)]])
    assert len(calls) == 2 and len(calls[1]) < 3 * len(calls[0])
    _forget()
    assert surface.hazards_for([RUN]).covers(_at(1)) and len(calls) == 2    # none lost


def test_service_road_tiles(fake, monkeypatch):
    calls = _osm(monkeypatch, [_way({"highway": "service"}, 0.5, 1.5)])
    c = routing.Candidate(coords=RUN, distance_km=2.9, ascent_m=0, paved_frac=1,
                          unpaved_frac=0, road_names=[routing.RoadName("", 3)] * len(RUN))
    surface.service_roads_for([c])
    ways, tiles = dict(surface._service_ways), {t: v[1] for t, v in
                                                surface._service_tiles.items()}
    _forget()
    surface.service_roads_for([c])
    assert len(calls) == 1 and set(surface._service_ways) == set(ways) == {7}
    assert {t: v[1] for t, v in surface._service_tiles.items()} == tiles
    hw, geom = surface._service_ways[7]
    assert hw == "service" and geom[0] == pytest.approx(ways[7][1][0], abs=1e-5)


def test_speed_limits_and_numbered_roads(fake, monkeypatch):
    calls = _osm(monkeypatch, [
        _way({"highway": "secondary", "maxspeed": "55 mph", "name": "Race St"}, 0, 5)])
    s, w = _at(0)
    first = surface.cached_fast_roads(s, w - .02, s + .1, w + .02)
    _forget()
    # a smaller box inside the stored one is enough
    again = surface.cached_fast_roads(s + .02, w - .01, s + .05, w + .01)
    n = len(calls)                                # one per 0.2 degree tile
    assert n == len(first.tiles) and again.tiles <= first.tiles
    assert again.kind(_at(2), "Race St") == first.kind(_at(2), "Race St")
    assert again.kind(_at(2), "Race St").fast and not again.kind(_at(2), "Oak St").fast
    surface.cached_fast_roads(s + 1, w, s + 1.1, w + .02)                 # elsewhere
    assert len(calls) > n


def test_cafes(fake, monkeypatch):
    calls = _osm(monkeypatch, [{"type": "node", "lat": 40.1, "lon": -88.2, "tags": {
        "name": "Café A", "opening_hours": "24/7"}}])
    before = cafes.cafes_near(40.1, -88.2, 20)
    _forget()
    assert cafes.cafes_near(40.1, -88.2, 20) == before and len(calls) == 1


def test_a_failed_read_is_never_stored(fake, monkeypatch):
    def down(*a, **k):
        raise RuntimeError("no Overpass")
    monkeypatch.setattr(surface, "overpass_json", down)
    for read in (lambda: surface.hazards_for([RUN]),
                 lambda: cafes.cafes_near(40.1, -88.2, 20),
                 lambda: surface.cached_fast_roads(40.0, -88.3, 40.1, -88.2)):
        with pytest.raises(RuntimeError):
            read()
    assert not fake.data


def test_old_or_odd_tiles_are_read_again(fake, monkeypatch):
    calls = _osm(monkeypatch, [])
    surface.hazards_for([RUN])
    later = time.time() + surface.STORED_MAP_S + 60
    _forget()
    monkeypatch.setattr(surface.time, "time", lambda: later)
    surface.hazards_for([RUN])
    assert len(calls) == 2
    monkeypatch.undo()


def test_unreadable_stored_values_fall_back_to_osm(fake, monkeypatch):
    calls = _osm(monkeypatch, [])
    surface.hazards_for([RUN])
    for k in fake.data:
        fake.data[k] = store._pack({t: [int(time.time()), [], [[1]]]
                                    for t in store._unpack(fake.data[k])})
    n = len(calls)
    store.put_many({surface._fast_key((i, j)): "nonsense" for i in range(198, 202)
                    for j in range(-443, -439)})
    _forget()
    surface.hazards_for([RUN])
    assert len(calls) == n + 1
    src = surface.cached_fast_roads(40.0, -88.3, 40.1, -88.2)
    assert len(calls) == n + 1 + len(src.tiles)

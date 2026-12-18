"""Service roads / parking lots ("weird roads"): finding, matching, scoring. Offline."""
from windroute import planner, routing, scoring, surface
from windroute.models import Candidate

RN = routing.RoadName


def _line(n, lat0=40.10, step=0.0009):
    """n points going north ~100 m apart."""
    return [(lat0 + i * step, -88.20) for i in range(n)]


def _cand(coords, names):
    return Candidate(coords=coords, distance_km=1.0, ascent_m=0.0, paved_frac=1.0,
                     unpaved_frac=0.0, road_names=names)


def _index(ways):
    """A ServiceRoads built from fake Overpass ways [(highway, [(lat, lng), ...])]."""
    return surface.ServiceRoads().add_ways([(hw, tuple(g)) for hw, g in ways])


def test_unnamed_runs_skip_named_paths_and_short_bits():
    pts = _line(12)
    names = ([RN("Main St", 3)] * 3 + [RN("", 3)] * 4 + [RN("", 6)] * 3   # path: skipped
             + [RN("Oak St", 3)] * 2)
    runs = surface.unnamed_runs([_cand(pts, names), _cand(pts, names)])  # dup route
    assert len(runs) == 1
    assert runs[0][0] == pts[3] and runs[0][-1] == pts[7]
    short = [RN("A", 3), RN("", 3), RN("B", 3), RN("B", 3)]              # ~100 m: kept
    tiny = surface.unnamed_runs([_cand([(40, -88), (40.0003, -88), (40.0006, -88),
                                        (40.0009, -88)], short)])
    assert len(tiny) == 0                                                # 33 m: skipped


def test_index_matches_only_near_points():
    src = _index([("service", [(40.1000, -88.2000), (40.1050, -88.2000)]),
                  ("track", [(40.2000, -88.2000), (40.2050, -88.2000)])])
    assert src.kind((40.1020, -88.20005)) == "service"         # ~4 m off the way
    assert src.kind((40.1020, -88.2010)) is None               # ~85 m off
    assert src.kind((40.2020, -88.2000)) == "track"


def test_service_share_counts_unnamed_service_but_not_the_ends():
    pts = _line(30)                                    # ~2.9 km going north
    names = [RN("", 3)] * 30                           # all unnamed
    src = _index([("service", [(pts[0][0] - 0.001, -88.2), (pts[-1][0] + 0.001, -88.2)])])
    c = _cand(pts, names)
    planner._set_service(c, src, "road")
    # 3 km on service, minus the free 300 m at each end
    assert abs(c.service_frac - (2.9 - 0.6) / 2.9) < 0.04
    named = _cand(pts, [RN("Elm St", 3)] * 30)          # same line, but a named street
    planner._set_service(named, src, "road")
    assert named.service_frac == 0.0


def test_tracks_count_on_road_rides_only():
    pts = _line(30)
    src = _index([("track", [(pts[0][0] - 0.001, -88.2), (pts[-1][0] + 0.001, -88.2)])])
    road, gravel = _cand(pts, [RN("", 3)] * 30), _cand(pts, [RN("", 3)] * 30)
    planner._set_service(road, src, "road")
    planner._set_service(gravel, src, "gravel")
    assert road.service_frac > 0.5 and gravel.service_frac == 0.0


def test_score_charges_service_beyond_the_free_band():
    w = scoring.RouteWeights()
    base = _cand(_line(5), [RN("A", 3)] * 5)
    svc = _cand(_line(5), [RN("A", 3)] * 5)
    svc.service_frac = 0.06
    scoring.evaluate([base, svc], scoring.Wind(270, 0, 0, "2026-12-17T08:00"), "road", 1.0, 0.5)
    assert abs((base.total_score - svc.total_score) - w.w_service * (0.06 - 0.01)) < 1e-9


def test_failed_lookup_leaves_routes_alone():
    import concurrent.futures
    f = concurrent.futures.Future()
    f.set_exception(RuntimeError("overpass down"))
    c = _cand(_line(5), [RN("", 3)] * 5)
    note, src = planner._apply_service_roads([c], f, "road")
    assert src is None and c.service_frac == 0.0 and "couldn't check" in note


def test_fast_road_found_mid_way_along_a_long_straight_segment():
    """A 55 mph state route mapped with nodes 3 km apart: the middle of the segment
    is far from both nodes' grid cells, and must still be found."""
    src = surface.FastRoads()
    orig = surface.overpass_json
    surface.overpass_json = lambda q, t, **k: [{
        "tags": {"highway": "primary", "ref": "IL 47", "maxspeed": "55 mph"},
        "geometry": [{"lat": 40.00, "lon": -88.30}, {"lat": 40.03, "lon": -88.30}]}]
    try:
        src.build_bbox(39.9, -88.4, 40.1, -88.2)
    finally:
        surface.overpass_json = orig
    k = src.kind((40.015, -88.30), "IL 47")
    assert k.fast and k.tier == "state"


def test_tiles_are_fetched_once_then_cached(monkeypatch):
    surface.clear_service_cache()
    queries = []

    def fake(q, t, **k):
        queries.append(q)
        return [{"id": 1, "tags": {"highway": "service"},
                 "geometry": [{"lat": 40.1000, "lon": -88.2000}, {"lat": 40.1050, "lon": -88.2000}]}]
    monkeypatch.setattr(surface, "overpass_json", fake)
    pts = [(40.1000 + i * 0.0005, -88.2) for i in range(11)]
    c = _cand(pts, [RN("", 3)] * 11)
    a = surface.service_roads_for([c])
    b = surface.service_roads_for([c])                      # all tiles cached now
    assert len(queries) == 1 and "out tags geom" in queries[0]
    assert a.kind((40.102, -88.2)) == b.kind((40.102, -88.2)) == "service"
    surface.clear_service_cache()

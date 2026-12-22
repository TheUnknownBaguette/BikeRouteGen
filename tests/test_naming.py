"""Route names (windroute/naming.py), on a tiny made-up place list."""
from types import SimpleNamespace as NS

from windroute import naming
from windroute.naming import PlaceIndex, name_routes, route_facts

KM = 1 / 111.32                       # degrees of latitude per km
LAT0, LNG0 = 10.0, 20.0               # a made-up spot (lng scale ~ cos 10deg ~ 0.985)


def at(north_km, east_km):
    return (LAT0 + north_km * KM, LNG0 + east_km * KM / 0.9848)


PLACES = [
    ("Startville", *at(0, 0), 20000),
    ("Alpha", *at(18, 0), 1500),          # 18 km north
    ("Bravo", *at(10, 12), 900),          # NE, the other side of a loop
    ("Ghost Town", *at(40, -40), 5000),   # nowhere near any route
]
INDEX = PlaceIndex(PLACES)


def line(*pts, step_km=0.5):
    """A route through the given (north_km, east_km) points, a point every ~step."""
    out = []
    for (n0, e0), (n1, e1) in zip(pts, pts[1:]):
        d = max(1, int(((n1 - n0) ** 2 + (e1 - e0) ** 2) ** 0.5 / step_km))
        out += [at(n0 + (n1 - n0) * k / d, e0 + (e1 - e0) * k / d) for k in range(d)]
    out.append(at(*pts[-1]))
    return out


def route(pts, shape="loop", km=50.0, out=0.0, back=0.0, label=""):
    return NS(coords=line(*pts), shape=shape, distance_km=km, head_out_mph=out,
              head_back_mph=back, label=label)


LOOP = route([(0, 0), (18, 0), (10, 12), (0, 0)])               # via Alpha and Bravo
ALPHA_OUT_BACK = route([(0, 0), (18, 0), (0, 0)], shape="out-and-back", km=30)
EMPTY_LOOP = route([(0, 0), (-8, -3), (-10, -12), (0, 0)])      # SW, no places


def test_anchor_is_the_farthest_place_and_loop_gets_a_pair():
    f = route_facts(LOOP, INDEX)
    assert f.anchor == "Alpha"                  # 18 km out beats Bravo (~15.6 km)
    assert f.second == "Bravo"
    names = naming.candidate_names(f)
    assert (4, "Alpha–Bravo Loop") in names     # in the order the route visits them


def test_anchor_skips_the_start_town():
    f = route_facts(ALPHA_OUT_BACK, INDEX)
    assert f.anchor == "Alpha" and not f.anchor_is_start
    assert "Alpha Out & Back" in [n for _, n in naming.candidate_names(f)]


def test_start_town_used_when_nothing_else_is_near():
    tiny = route([(0, 0), (1.5, 0), (1.5, 1.5), (0, 0)], km=6)
    f = route_facts(tiny, INDEX)
    assert f.anchor == "Startville" and f.anchor_is_start
    names = [n for _, n in naming.candidate_names(f)]
    assert not any("to Startville" in n or "from Startville" in n for n in names)


def test_compass_fallback_with_no_place_in_range():
    empty = PlaceIndex([])
    [name] = name_routes([EMPTY_LOOP], empty)
    assert name in ("Southwest Loop", "Little Southwest Loop", "Big Southwest Loop")
    f = route_facts(EMPTY_LOOP, empty)
    assert f.anchor is None
    assert naming.ordered_names(f, naming.route_hash(EMPTY_LOOP.coords))[0] == \
        "Southwest Loop"


def test_names_are_unique_within_a_plan():
    # the same route five times over still gets five different names
    names = name_routes([LOOP] * 5 + [ALPHA_OUT_BACK] * 3 + [EMPTY_LOOP] * 3, INDEX)
    assert len(set(names)) == len(names)


def test_same_route_same_name():
    a = name_routes([LOOP, ALPHA_OUT_BACK], INDEX)
    b = name_routes([route([(0, 0), (18, 0), (10, 12), (0, 0)]),
                     route([(0, 0), (18, 0), (0, 0)], shape="out-and-back", km=30)],
                    INDEX)
    assert a == b
    assert naming.route_hash(LOOP.coords) == naming.route_hash(list(LOOP.coords))


def test_names_only_use_listed_places_and_stay_short():
    listed = {p[0] for p in PLACES}
    stock = {"Tour", "de", "Loop", "Block", "Lollipop", "Out", "&", "Back", "Small",
             "Big", "Little", "The", "Long", "Way", "to", "from", "Quick", "Spin",
             "Into", "the", "Wind", "Tailwind", "Home", "II", "III", "IV", "V", "VI"}
    stock |= {w for ws in naming.ALLITERATION.values() for w in ws}
    stock |= {"North", "Northeast", "East", "Southeast", "South", "Southwest", "West",
              "Northwest"}
    routes = [LOOP, ALPHA_OUT_BACK, EMPTY_LOOP,
              route([(0, 0), (18, 0), (10, 12), (0, 0)], km=120, back=-9),
              route([(0, 0), (18, 0), (0, 0)], shape="out-and-back", km=25, out=12),
              route([(0, 0), (0, 12), (10, 12), (10, 0), (0, 0)], shape="rectangle",
                    km=35)]
    for n in name_routes(routes * 2, INDEX):
        assert len(n) <= naming.MAX_NAME
        leftover = n
        for place in sorted(listed, key=len, reverse=True):
            leftover = leftover.replace(place, " ")
        assert "Ghost" not in n
        for w in leftover.replace("–", " ").split():
            assert w in stock, (n, w)


def test_wind_and_distance_patterns():
    f = route_facts(route([(0, 0), (18, 0), (0, 0)], shape="out-and-back", km=120,
                          out=12, back=-8), INDEX)
    names = [n for _, n in naming.candidate_names(f)]
    assert "Tailwind Home from Alpha" in names
    assert "Into the Wind to Alpha" in names
    assert "The Long Way to Alpha" in names


def test_club_label_is_kept_as_the_name():
    club = route([(0, 0), (18, 0), (10, 12), (0, 0)], label="Homer Lake")
    assert name_routes([club, LOOP], INDEX)[0] == "Homer Lake"


def test_name_plan_sets_options_and_candidates():
    a = route([(0, 0), (18, 0), (10, 12), (0, 0)])
    b = route([(0, 0), (18, 0), (0, 0)], shape="out-and-back", km=30)
    opt = NS(candidate=b, name="")
    naming.name_plan([opt], [a, b], INDEX)
    assert opt.name == b.name and a.name and a.name != b.name


def test_alliteration_initial_folds_accents():
    assert naming._initial("Évian") == "E"
    assert naming._initial("Москва") == ""


def test_a_skirted_place_can_anchor_but_not_as_a_tour():
    # passes 2.5 km west of Alpha: outside its pass radius, inside "near"
    f = route_facts(route([(0, 0), (18, -2.5), (12, -6), (0, 0)]), INDEX)
    assert f.anchor == "Alpha" and not f.anchor_through
    assert "Tour de Alpha" not in [n for _, n in naming.candidate_names(f)]


def test_a_twin_town_next_to_the_start_is_part_of_the_start():
    twin = PlaceIndex(PLACES + [("Twinton", *at(0, 4), 40000)])   # 4 km east
    f = route_facts(route([(0, 0), (0, 5), (2, 5), (2, 0), (0, 0)], km=14), twin)
    assert f.anchor == "Startville" and f.anchor_is_start


def test_wind_only_changes_the_name_to_a_wind_story():
    for pts in ([(0, 0), (18, 0), (10, 12), (0, 0)], [(0, 0), (18, 0), (0, 0)],
                [(0, 0), (18, 0), (12, -6), (0, 0)], [(0, 0), (10, 12), (0, 0)]):
        calm = name_routes([route(pts)], INDEX)[0]
        windy = name_routes([route(pts, out=12, back=-9)], INDEX)[0]
        assert windy == calm or windy.startswith(naming.WIND_PREFIXES), (calm, windy)


def test_gpx_and_tcx_names_survive_ampersands_and_accents(tmp_path):
    import datetime as dt
    import xml.etree.ElementTree as ET
    from windroute import cues, render
    name, co = "Alpha Out & Back – Łódź", line((0, 0), (2, 0))
    gpx = tmp_path / "r.gpx"
    render.write_gpx(co, str(gpx), name=name)
    assert ET.parse(gpx).getroot().find(".//{*}name").text == name
    tcx = cues.tcx_bytes(co, None, [], name=name, start=dt.datetime(2026, 1, 1),
                         speed_kmh=25)
    ET.fromstring(tcx)                          # well-formed (TCX names are cut to 15)


def test_an_out_and_back_is_never_called_a_loop():
    lindex = PlaceIndex([("Startville", *at(0, 0), 20000), ("Lima", *at(18, 0), 900),
                         ("Carver", *at(0, 18), 900)])
    names = name_routes([route([(0, 0), (18, 0), (0, 0)], shape="out-and-back")] * 6
                        + [route([(0, 0), (0, 18), (0, 0)], shape="out-and-back")] * 6,
                        lindex)
    for n in names:
        assert not any(w in n.split() for w in naming.LOOP_WORDS), n


def test_a_name_does_not_swallow_the_reasons():
    from windroute.models import RouteOption
    o = RouteOption(None, "recommended", "Top pick", ["good wind line"])
    assert o.reasons == ["good wind line"] and o.name == ""

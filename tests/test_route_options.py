"""Which routes get the alternative slots. Offline."""
from windroute import scoring
from windroute.models import Candidate, Wind

SOUTH = Wind(180, 15, 30, "")


def _cand(score, dlng, shape="loop", km=48.0):
    """Out-and-back line on its own meridian (dlng apart = different roads)."""
    c = Candidate(coords=[(41.5 - i * 0.002, -87.9 + dlng) for i in range(60)],
                  distance_km=km, ascent_m=0, unpaved_frac=0, paved_frac=1, shape=shape)
    c.total_score = score
    return c


def _picks(*cands):
    ranked = sorted(cands, key=lambda c: -c.total_score)
    return [o.candidate for o in scoring.select_route_options(ranked, SOUTH, "road", 48)]


def test_a_leftover_slot_is_not_the_worst_route_just_for_being_odd():
    top = _cand(1.03, 0.0, "lollipop")
    second, third = _cand(1.02, 0.02, "rectangle"), _cand(0.92, 0.04, "rectangle")
    odd = _cand(0.73, 0.2, "loop", km=50.9)
    assert _picks(top, second, third, odd) == [top, second, third]


def test_a_near_clone_of_the_pick_still_loses_to_different_roads():
    top, clone = _cand(0.80, 0.0), _cand(0.79, 0.0)
    other, another = _cand(0.70, 0.05), _cand(0.68, 0.10)
    assert clone not in _picks(top, clone, other, another)


def test_closer_distance_does_not_promote_a_much_worse_route():
    top = _cand(1.0, 0.0, km=46.0)
    bad = _cand(0.6, 0.05, km=48.0)
    good = _cand(0.9, 0.10, km=46.2)
    fine = _cand(0.85, 0.15, km=46.1)
    assert bad not in _picks(top, bad, good, fine)
    near = _cand(0.95, 0.05, km=48.0)
    assert _picks(top, near, good)[1] is near


# --------------------------------------------------------------------------- #
# Wording (Dec 22 live test)
# --------------------------------------------------------------------------- #
def test_a_plan_by_time_talks_about_time():
    from windroute import scoring
    from tests.test_workout import NORTH_WIND, _out_back
    a, b = _out_back(20.0), _out_back(27.0)
    b.shape = "loop"
    for c, err in ((a, -.05), (b, 0.0)):
        c.time_error, c.ride_hours, c.total_score = err, 2 * (1 + err), 1.0
    timed = scoring.select_route_options([a, b], NORTH_WIND, "road", 54.0, 1, duration_min=120)
    assert timed[1].headline == "Closer to your time"
    assert timed[1].reasons[0] == "closest to the time you asked for (2:00)"
    assert "distance" not in " ".join(timed[1].reasons + [timed[1].headline])
    plain = scoring.select_route_options([a, b], NORTH_WIND, "road", 54.0, 1)
    assert plain[1].headline == "Closer to your distance"


def test_little_wind_is_called_light_not_into_wind_first():
    from windroute import scoring
    from windroute.models import Wind
    from tests.test_workout import _out_back

    def verdict(mph, deg=0.0):
        c = _out_back(20.0)
        scoring.evaluate([c], Wind(deg, mph, mph, "x"), "road", 40.0)
        assert mph < 2 or c.wind_score != 0 or deg
        return c, scoring.wind_verdict(c)
    c, said = verdict(1.5)
    assert said == "light wind, direction doesn't matter much" and c.wind_score > 0.2
    assert "little wind out" in scoring.wind_summary(c)
    assert verdict(12.0)[1] == "into wind first"
    assert verdict(15.0, 90.0)[1] == "mostly crosswind"          # strong, but from the side

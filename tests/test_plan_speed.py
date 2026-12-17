"""Plan-speed plumbing: wind prefetch + in-flight joining, parallel refine."""
import threading
import time

from windroute import planner, wind


def _fake_get(calls, delay=0.2):
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"hourly": {"time": []}}]

    def get(*a, **k):
        calls.append(1)
        time.sleep(delay)
        return R()
    return get


def test_concurrent_forecast_fetches_share_one_request(monkeypatch):
    calls = []
    monkeypatch.setattr(wind.requests, "get", _fake_get(calls))
    wind._forecast_cache.clear()
    pts = [(40.111, -88.222), (40.2, -88.3)]
    out = []
    ts = [threading.Thread(target=lambda: out.append(wind._open_meteo_hourlies(pts)))
          for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(calls) == 1 and len(out) == 3
    assert not wind._forecast_inflight


def test_prefetch_forecast_warms_the_plan_lookup(monkeypatch):
    calls = []
    monkeypatch.setattr(wind.requests, "get", _fake_get(calls, delay=0))
    wind._forecast_cache.clear()
    wind.prefetch_forecast(40.11, -88.24, 48)
    wind._open_meteo_hourlies(wind._field_points(40.11, -88.24, 48))
    assert len(calls) == 1


def test_prefetch_area_only_fetches_wind_for_an_exact_start(monkeypatch):
    seen = []
    monkeypatch.setattr(planner, "_start_fast_roads",
                        lambda *a: planner._background.submit(lambda: None))
    monkeypatch.setattr(planner.engine, "prefetch_forecast",
                        lambda *a: seen.append(a))
    planner.prefetch_area(40.1, -88.2, 48).result()
    planner.prefetch_area(40.1, -88.2, 48, exact=True).result()
    planner._background.submit(lambda: None).result()
    deadline = time.time() + 2
    while not seen and time.time() < deadline:
        time.sleep(0.01)
    assert seen == [(40.1, -88.2, 48)]


def test_refine_runs_seeds_side_by_side(monkeypatch):
    class C:
        def __init__(self, n):
            self.waypoints, self.total_score, self.n = [1, 2, 3, 4], 0.0, n

    active, peak, lock = [0], [0], threading.Lock()

    def fake_refine(seed, *a, **k):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.2)
        with lock:
            active[0] -= 1
        return (C(seed.n + 10) if seed.n == 1 else seed), 3

    monkeypatch.setattr(planner.engine, "refine_candidate", fake_refine)
    cands = [C(0), C(1), C(2)]
    note = planner._refine_candidates(
        cands, cands, api_key="k", ride_type="road", wind=None, target_km=40,
        tolerance_km=3, weights=None, busy_baseline=0, osm_src=None, corr_cache=None)
    assert peak[0] == min(planner.REFINE_TOP, 3) > 1
    assert [c.n for c in cands] == [0, 11, 2]          # improved seed swapped in place
    assert "1 improved" in note and "6 extra ORS calls" in note


def test_stopwatch_books_each_stage_and_total(monkeypatch):
    ticks = iter([0.0, 1.0, 1.5, 4.0, 4.25])
    monkeypatch.setattr(planner.time, "perf_counter", lambda: next(ticks))
    sw = planner._Stopwatch()          # t0 = 0.0
    sw.lap("geocode")                  # 1.0
    sw.lap("wind")                     # 1.5
    sw.lap("geocode")                  # 4.0: a repeat stage adds up
    t = sw.result()                    # total at 4.25
    assert t == {"geocode": 3.5, "wind": 0.5, "total": 4.25}
    line = planner.PlanResult("x", None, None, None, [], [], timings=t).timing_line()
    assert line == "geocode 3.50s, wind 0.50s, total 4.25s"

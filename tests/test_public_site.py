"""What a stranger with the link can do, and what a visitor gives away (offline).

- The per-visitor limits can't be dodged with a made-up address header.
- Route files really go after an hour, as the privacy page says.
- Over-long text is refused before any slow parsing.
- Uploads to Ride with GPS (public there) don't say where or when the ride starts.
"""
import io
import os
import time

import pytest
from PIL import Image

import webapp
from test_hardening import _result
from windroute import cli, exposure, planner


def _ip(headers, peer="10.0.0.1"):
    with webapp.app.test_request_context("/", headers=headers,
                                         environ_base={"REMOTE_ADDR": peer}):
        return webapp._client_ip()


# --- who is asking ---------------------------------------------------------- #
def test_on_render_the_visitor_is_cloudflares_address(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    real = {"CF-Connecting-IP": "198.51.100.7"}
    assert _ip({**real, "X-Forwarded-For": "1.1.1.1, 198.51.100.7"}) == "198.51.100.7"
    assert _ip({**real, "X-Forwarded-For": "2.2.2.2, 198.51.100.7"}) == "198.51.100.7"


def test_one_ipv6_home_is_one_visitor(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    a = _ip({"CF-Connecting-IP": "2001:db8:1:2::1"})
    assert a == _ip({"CF-Connecting-IP": "2001:db8:1:2:ffff::9"})
    assert a != _ip({"CF-Connecting-IP": "2001:db8:1:3::1"})


def test_off_render_no_header_is_believed(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    assert _ip({"CF-Connecting-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"},
               peer="192.0.2.4") == "192.0.2.4"


def test_address_suggestions_are_limited(monkeypatch):
    monkeypatch.setattr(webapp, "_rl_hits", webapp.defaultdict(list))
    monkeypatch.setattr(webapp, "RL_MAX_SUGGEST", 3)
    asked = []
    monkeypatch.setattr(webapp.engine, "suggest_places",
                        lambda q, **kw: asked.append(q) or [{"label": q, "lat": 1, "lng": 2}])
    client = webapp.app.test_client()
    codes = [client.get("/suggest?q=Mok").status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert len(asked) == 3


# --- over-long text --------------------------------------------------------- #
@pytest.mark.parametrize("field", ["location", "ride_area", "start"])
def test_over_long_text_is_refused_before_any_lookup(monkeypatch, field):
    def looked_up(*a, **k):
        raise AssertionError("looked something up")
    monkeypatch.setattr(planner.engine, "geocode", looked_up)
    asked = {"location": "Chicago, IL", "distance": 20, "start": "2026-06-15T08:00",
             "ride_area": None, field: "1" * 201}
    with pytest.raises(ValueError, match="too long"):
        planner.plan_routes(**asked)


def test_geocode_refuses_over_long_text():
    from windroute.geocode import geocode
    with pytest.raises(ValueError, match="too long"):
        geocode("1" * 201)


def test_over_long_picked_label_is_refused(monkeypatch):
    # with a picked point the planner only gets "lat,lng", so the label needs its own check
    monkeypatch.setattr(webapp, "_rate_limited", lambda ip: False)
    monkeypatch.setattr(planner.engine, "geocode",
                        lambda *a, **k: pytest.fail("looked something up"))
    long = "x" * 5000
    r = webapp.app.test_client().post("/plan", data={
        "location": long, "picked_label": long, "picked_lat": "41.5", "picked_lng": "-87.8",
        "distance": "20"})
    assert r.status_code == 400
    assert b"too long" in r.data


# --- what an upload says ---------------------------------------------------- #
def _home_result():
    result = _result()
    result.location_label = "123 Example Street, Springfield"
    return result


def test_upload_text_leaves_out_the_address_and_start_time():
    view = webapp.build_results(_home_result(), unit="mi", ride_type="road", pace=17,
                                distance=25)
    said = view["routes"][0]["rw_name"] + view["routes"][0]["rw_desc"]
    assert "Example" not in said and "Springfield" not in said
    assert "8:00" not in said
    assert "Wind:" in said                              # still says why this route


def test_uploaded_file_leaves_out_the_ride_date(monkeypatch):
    result = _home_result()
    result.options[0].candidate.road_names = ["A St", "B St", "B St"]
    view = webapp.build_results(result, unit="mi", ride_type="road", pace=17, distance=25)
    tcx = (webapp.OUT_DIR / view["routes"][0]["gpx"]).with_suffix(".tcx").read_text("utf-8")
    assert "2026-06-15" not in tcx


def test_cli_upload_text_leaves_out_the_address_and_start_time(monkeypatch, tmp_path):
    sent = {}

    def send(key, token, data, name, desc, filename):
        sent.update(name=name, desc=desc, data=data)
        return {"url": "https://ridewithgps.com/routes/1"}
    monkeypatch.setattr(cli.rwgps, "send_route", send)
    result, gpx = _home_result(), tmp_path / "r.gpx"
    gpx.write_text("<gpx/>")
    opt = result.options[0]
    opt.candidate.road_names = ["A St", "B St", "B St"]
    cli._send_to_rwgps(cli.rwgps.Credentials("k", "t"), gpx, opt.candidate, opt, result.when,
                       "mi", result.wind)
    assert "Example" not in sent["desc"] and "08:00" not in sent["desc"]
    assert b"2026-06-15" not in sent["data"]


def test_send_button_says_the_route_becomes_public(monkeypatch):
    monkeypatch.setattr(webapp, "_rate_limited", lambda ip: False)
    monkeypatch.setattr(webapp.planner, "plan_routes", lambda **kw: _result())
    monkeypatch.setattr(webapp, "_rwgps_config", lambda: ("k", "t", ""))
    page = webapp.app.test_client().post("/plan", data={
        "location": "Chicago, IL", "distance": "25"}).get_data(as_text=True)
    button = page.split("rwgps-send", 1)[1].split(">", 1)[0]
    assert "public" in button and "your Ride with GPS" not in button


# --- images from outside ---------------------------------------------------- #
def test_land_cover_reads_png_only(monkeypatch):
    buf = io.BytesIO()
    Image.new("L", (64, 64)).save(buf, "GIF")

    class Answer:
        content, headers, text = buf.getvalue(), {"content-type": "image/png"}, ""

        def raise_for_status(self):
            pass
    monkeypatch.setattr(exposure.requests, "get", lambda *a, **k: Answer())
    with pytest.raises(OSError):
        exposure._fetch(41.4, -88.0, 41.6, -87.7, 25.0)


# --- files left behind ------------------------------------------------------ #
@pytest.mark.parametrize("url", ["/download/", "/static/out/"])
def test_hour_old_route_files_are_gone_without_another_plan(monkeypatch, url):
    monkeypatch.setattr(webapp, "_last_sweep", 0.0)
    path = webapp.OUT_DIR / "0123abcd-0.gpx"
    path.write_text("<gpx/>")
    old = time.time() - webapp.MAX_AGE_S - 60
    os.utime(path, (old, old))
    assert webapp.app.test_client().get(url + path.name).status_code == 404
    assert not path.exists()

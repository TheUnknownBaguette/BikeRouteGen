"""pytest bootstrap for the test suite.

Puts the project root on `sys.path` so `import windroute` / `import webapp` resolve
during collection, regardless of where pytest is invoked from (with an editable
install, `pip install -e ".[dev]"` as CI does, it isn't needed; it lets a bare
checkout run `pytest` too). Run the tests with `pytest`, not `python tests/x.py`.
"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


import pytest
import urllib3.util.connection


def _refuse(address, *a, **k):
    raise OSError(f"the test suite is offline (tried {address[0]})")


# A test that forgets to stub a lookup fails that lookup at once, instead of reaching a
# real server and holding the run up (a stray Overpass read took ~40 s to give up).
urllib3.util.connection.create_connection = _refuse



@pytest.fixture(autouse=True)
def _no_store(monkeypatch):
    """No stored plans / links / map tiles unless a test sets up its own store."""
    from windroute import store
    for k in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(store, "_down_until", 0.0)
    monkeypatch.setattr(store, "_last_use", 0.0)


@pytest.fixture(autouse=True)
def _fresh_routing():
    """No routing answers or call counts left over from another test."""
    from windroute import routing
    routing.clear_ors_cache()


@pytest.fixture(autouse=True)
def _no_esri(monkeypatch):
    """Keep the suite offline: the Esri geocoder answers nothing unless a test
    stubs it itself (geocode() and /suggest try it first)."""
    from windroute import geocode as _g  # noqa: F401
    mod = sys.modules["windroute.geocode"]
    monkeypatch.setattr(mod, "_esri_find", lambda text, bias=None, count=3: [])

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


@pytest.fixture(autouse=True)
def _no_esri(monkeypatch):
    """Keep the suite offline: the Esri geocoder answers nothing unless a test
    stubs it itself (geocode() and /suggest try it first)."""
    from windroute import geocode as _g  # noqa: F401
    mod = sys.modules["windroute.geocode"]
    monkeypatch.setattr(mod, "_esri_find", lambda text, bias=None, count=3: [])

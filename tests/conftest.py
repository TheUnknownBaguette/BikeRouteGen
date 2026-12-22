import pytest

from windroute import surface


@pytest.fixture(autouse=True)
def _map_servers_start_healthy():
    """One test's failed map servers mustn't look like an outage to the next."""
    surface._mirror_failed.clear()
    yield

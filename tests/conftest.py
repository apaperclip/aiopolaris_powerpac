import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # fake_catalog helper

import pytest

from aiopolaris_powerpac import client


@pytest.fixture(autouse=True)
def _no_request_pacing(monkeypatch):
    """Tests talk to a local fake server; don't wait between requests."""
    monkeypatch.setattr(client, "DEFAULT_REQUEST_INTERVAL", 0.0)


@pytest.fixture
async def catalog(aiohttp_server):
    """(FakeCatalog, catalog URL with ctx) -- a fake PowerPAC site on localhost."""
    from fake_catalog import CTX, FakeCatalog

    fake = FakeCatalog()
    server = await aiohttp_server(fake.app())
    return fake, f"{server.make_url('/polaris/default.aspx')}?ctx={CTX}", server


@pytest.fixture
async def catalog_factory(aiohttp_server):
    """Async callable ``make(**FakeCatalog kwargs) -> (fake, url, server)``."""
    from fake_catalog import CTX, FakeCatalog

    async def make(**kw):
        fake = FakeCatalog(**kw)
        server = await aiohttp_server(fake.app())
        return fake, f"{server.make_url('/polaris/default.aspx')}?ctx={CTX}", server

    return make

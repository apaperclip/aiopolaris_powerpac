import pytest

from polaris_powerpac import client


@pytest.fixture(autouse=True)
def _no_request_pacing(monkeypatch):
    """Tests talk to a local fake server; don't wait between requests."""
    monkeypatch.setattr(client, "DEFAULT_REQUEST_INTERVAL", 0.0)

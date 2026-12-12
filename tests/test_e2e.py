"""End-to-end: real PolarisClient + run_check + Tracker against the fake catalog."""

import asyncio
import json
import logging
import socket
from collections import Counter
from datetime import date

import aiohttp
import pytest
from fake_catalog import CTX, GOOD, FakeCatalog

from aiopolaris_powerpac import (
    PolarisAuthError,
    PolarisClient,
    PolarisConnectionError,
    PolarisParseError,
    Tracker,
    run_check,
    summary,
)

TODAY = date(2026, 12, 11)


def make_client(url, creds=GOOD, **kw):
    return PolarisClient(url, *creds, **kw)


# --------------------------------------------------------------------------- #
# A full check
# --------------------------------------------------------------------------- #

async def test_run_check_end_to_end(catalog):
    fake, url, _ = catalog
    tracker = Tracker()
    async with make_client(url) as c:
        result = await run_check(c, tracker, TODAY)

    kinds = Counter(str(e.type) for e in result.events)
    assert kinds == {"checked_out": 7, "became_overdue": 2, "request_placed": 2}
    assert (result.details_fetched, result.details_pending, result.warnings) == (9, 0, [])
    assert len(result.account.checkouts) == 7 and len(result.titles) == 4

    # request budget: 1 login (2 requests), 2 account pages, 9 details, 1 search + 1 results, 2 availability
    assert fake.logins == 1 and fake.login_attempts == 1
    assert fake.count("itemsout") == 1 and fake.count("requests.aspx") == 1
    assert fake.count("ajaxiteminfo") == 7 and fake.count("ajaxrequestdetails") == 2
    assert fake.count("searchresults") == 1 and fake.count("ajaxResults") == 1
    assert fake.count("ajaxavailability") == 2           # per-copy detail for the 2 waiting holds

    assert [j.title for j in tracker.checked_out(TODAY)][:2] == ["Sample book one", "Sample book two"]
    waiting = tracker.requested(TODAY)
    assert len(waiting) == 2 and waiting[0].request.copy_counts["total"] == 4
    assert summary(tracker, TODAY).overdue == 2


@pytest.mark.parametrize("style", ["absolute", "rooted", "relative"])
async def test_details_links_resolve_in_every_url_style(catalog_factory, style):
    fake, url, _ = await catalog_factory(link_style=style)
    async with make_client(url) as c:
        result = await run_check(c, Tracker(), TODAY)
    assert result.details_fetched == 9 and result.warnings == []
    assert fake.count("ajaxiteminfo") == 7 and "patronaccount/patronaccount" not in " ".join(fake.hits)


async def test_second_check_reuses_session_and_skips_known_details(catalog):
    fake, url, _ = catalog
    tracker = Tracker()
    async with make_client(url) as c:
        await run_check(c, tracker, TODAY)
        before = len(fake.hits)
        result = await run_check(c, tracker, TODAY)
    assert result.events == [] and result.details_fetched == 0
    assert fake.logins == 1                                   # session reused
    later = fake.hits[before:]
    assert not any("ajaxiteminfo" in h or "ajaxrequestdetails" in h for h in later)
    assert len(later) == 6     # itemsout, requests, search, results, 2 availability


async def test_state_survives_json_roundtrip_between_checks(catalog):
    fake, url, _ = catalog
    tracker = Tracker()
    async with make_client(url) as c:
        await run_check(c, tracker, TODAY)
        saved = json.loads(json.dumps(tracker.to_dict()))     # what HA's Store does
        restored = Tracker.from_dict(saved)
        result = await run_check(c, restored, TODAY)
    assert result.events == [] and result.details_fetched == 0
    assert restored.to_dict() == saved
    assert len(restored.checked_out(TODAY)) == 7 and len(restored.requested(TODAY)) == 2
    json.dumps([j.as_row() for j in restored.journeys(TODAY)])


async def test_events_are_json_safe(catalog):
    _, url, _ = catalog
    async with make_client(url) as c:
        result = await run_check(c, Tracker(), TODAY)
    for ev in result.events:
        json.dumps(ev.data)                                   # HA bus data must be JSON-safe
        assert isinstance(ev.on, date) and ev.record_id and ev.title


# --------------------------------------------------------------------------- #
# Failure policy
# --------------------------------------------------------------------------- #

async def test_account_page_failure_leaves_tracker_untouched(catalog):
    fake, url, _ = catalog
    tracker = Tracker()
    async with make_client(url) as c:
        await run_check(c, tracker, TODAY)
        before = tracker.to_dict()
        fake.fail["itemsout"] = 500
        with pytest.raises(PolarisConnectionError) as err:
            await run_check(c, tracker, date(2026, 12, 12))
    assert err.value.status == 500 and tracker.to_dict() == before


async def test_paginated_list_is_refused_not_misread(catalog):
    fake, url, _ = catalog
    tracker = Tracker()
    async with make_client(url) as c:
        await run_check(c, tracker, TODAY)
        before = tracker.to_dict()
        fake.items_out = fake.items_out.replace("</table>", "</table><div>Page 1 of 3</div>")
        with pytest.raises(PolarisParseError, match="3 pages"):
            await run_check(c, tracker, date(2026, 12, 12))
    assert tracker.to_dict() == before            # no false "returned" for books on page 2


async def test_title_search_failure_does_not_block_the_check(catalog):
    fake, url, _ = catalog
    fake.fail["ajaxResults"] = 503
    tracker = Tracker()
    async with make_client(url) as c:
        result = await run_check(c, tracker, TODAY)
    assert result.titles == {} and "Title search" in result.warnings[0]
    assert len(result.events) == 11 and len(tracker.open_loans) == 7


async def test_failed_details_are_retried_next_check(catalog):
    fake, url, _ = catalog
    fake.fail["ajaxiteminfo"] = 500
    tracker = Tracker()
    async with make_client(url) as c:
        first = await run_check(c, tracker, TODAY)
        assert first.details_pending == 7 and len(first.warnings) == 7
        assert len(tracker.open_loans) == 7                   # still recorded
        del fake.fail["ajaxiteminfo"]
        second = await run_check(c, tracker, TODAY)
    assert second.details_fetched == 7 and second.details_pending == 0
    assert fake.count("ajaxrequestdetails") == 2              # not refetched


async def test_session_expiry_is_handled_transparently(catalog):
    fake, url, _ = catalog
    tracker = Tracker()
    async with make_client(url) as c:
        await run_check(c, tracker, TODAY)
        fake.expire_sessions()
        result = await run_check(c, tracker, TODAY)
    assert result.events == [] and fake.logins == 2


# --------------------------------------------------------------------------- #
# Login safety
# --------------------------------------------------------------------------- #

async def test_bad_credentials_are_tried_exactly_once(catalog):
    """The catalog locks a card after 5 failures: never retry automatically."""
    fake, url, _ = catalog
    async with make_client(url, ("1234", "9999")) as c:
        with pytest.raises(PolarisAuthError, match="incorrect"):
            await run_check(c, Tracker(), TODAY)
    assert fake.login_attempts == 1 and fake.logins == 0
    assert fake.count("itemsout") == 0                         # nothing fetched afterwards


async def test_secrets_never_appear_in_logs_or_errors(aiohttp_server, caplog):
    card, pin = "29999000111222", "73914"
    fake = FakeCatalog(good=(card, pin))
    server = await aiohttp_server(fake.app())
    url = f"{server.make_url('/polaris/default.aspx')}?ctx={CTX}"
    caplog.set_level(logging.DEBUG)
    async with make_client(url, (card, pin)) as c:
        await run_check(c, Tracker(), TODAY)
    async with make_client(url, (card, "00000")) as bad:
        with pytest.raises(PolarisAuthError) as err:
            await bad.login()
    assert card not in caplog.text and pin not in caplog.text
    assert card not in str(err.value) and "00000" not in str(err.value)
    assert card not in repr(bad.__dict__.get("_base")) and card not in bad.base_url


# --------------------------------------------------------------------------- #
# Catalog discovery and public lookups
# --------------------------------------------------------------------------- #

async def test_homepage_url_is_resolved_to_the_catalog(catalog):
    fake, _, server = catalog
    async with make_client(str(server.make_url("/"))) as c:
        base = await c.verify_catalog()
        assert base.endswith("/polaris/") and c.ctx == CTX
        assert len((await c.get_account()).checkouts) == 7
    assert fake.hits[:2] == ["/logon.aspx", "/"]       # tries the URL as typed, then the homepage


async def test_title_info_and_copy_status(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        info = await c.get_copy_status("1521441")
    assert info.copies.total == 4 and info.copies.available == 4
    assert [b.name for b in info.branches] == ["Main Library", "Park Branch", "Riverside Library"]
    assert info.copies_available == 4 and info.current_requests == 0
    assert fake.count("title.aspx") == 1 and fake.count("ajaxavailability") == 1


async def test_title_info_without_availability_is_one_request(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        info = await c.get_title_info("1521441", availability=False)
    assert info.branches is None and info.copies is None and fake.count("ajaxavailability") == 0


async def test_get_titles_batches_and_skips_unknown_ids(catalog):
    fake, url, _ = catalog
    ids = ["2605997", "1521441", "4272109", "1941165", "999", None, "2605997"]
    async with make_client(url) as c:
        found = await c.get_titles(ids, copy_details_for=["2605997", "999", None], batch_size=2)
    assert sorted(found) == ["1521441", "1941165", "2605997", "4272109"]
    assert found["2605997"].copies is not None and found["1521441"].copies is None
    assert fake.count("searchresults") == 3                      # 5 unique ids / batch of 2
    assert fake.count("ajaxavailability") == 1                   # unknown "999" skipped


async def test_get_titles_with_nothing_to_look_up_makes_no_requests(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        assert await c.get_titles([None, ""]) == {}
    assert fake.hits == []


# --------------------------------------------------------------------------- #
# Session handling (Home Assistant: inject-websession)
# --------------------------------------------------------------------------- #

async def test_injected_session_is_used_and_never_closed(catalog):
    fake, url, _ = catalog
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        client = make_client(url, session=session)
        await client.get_account()
        await client.close()
        await client.close()
        assert not session.closed                               # the owner closes it, not us
        assert any(c.key == "auth" for c in session.cookie_jar)  # login cookie lives in *its* jar
        assert "User-Agent" not in session.headers               # we don't mutate shared sessions
        assert (await client.get_account()).checkouts           # still usable after close()


async def test_owned_session_is_closed_and_close_is_idempotent(catalog):
    _, url, _ = catalog
    client = make_client(url)
    await client.get_account()
    session = client._session
    assert session is not None and not session.closed
    await client.close()
    await client.close()
    assert session.closed and client._session is None


async def test_logout_ends_the_server_session(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        await c.logout()                                        # not logged in: no request
        assert fake.logouts == 0
        await c.get_account()
        await c.logout()
        await c.logout()
        assert fake.logouts == 1 and not fake.sessions
        await c.get_account()                                   # logs in again
    assert fake.logins == 2


# --------------------------------------------------------------------------- #
# Network failures and event-loop friendliness
# --------------------------------------------------------------------------- #

async def test_connection_refused_is_a_connection_error():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    async with make_client(f"http://127.0.0.1:{port}/polaris/") as c:
        with pytest.raises(PolarisConnectionError) as err:
            await c.verify_catalog()
    assert err.value.status is None and f":{port}" in str(err.value)


async def test_timeout_is_a_connection_error(catalog):
    fake, url, _ = catalog
    fake.slow["logon.aspx"] = 1.0
    async with make_client(url, timeout=0.15) as c:
        with pytest.raises(PolarisConnectionError):
            await c.get_account()


async def test_parsing_runs_in_a_worker_thread_by_default(catalog, monkeypatch):
    _, url, _ = catalog
    calls = []
    real = asyncio.to_thread

    async def spy(fn, *args):
        calls.append(fn.__name__)
        return await real(fn, *args)

    monkeypatch.setattr(asyncio, "to_thread", spy)
    async with make_client(url) as c:
        await c.get_account()
    assert {"parse_checkouts", "parse_holds", "hidden_form_fields"} <= set(calls)

    calls.clear()
    async with make_client(url, parse_in_thread=False) as c:
        assert len((await c.get_account()).checkouts) == 7
    assert calls == []


async def test_requests_are_never_concurrent(catalog):
    """HA may call several client methods at once; the client serialises them."""
    fake, url, _ = catalog
    active = peak = 0
    original = PolarisClient._request

    async def tracked(self, *a, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            return await original(self, *a, **kw)
        finally:
            active -= 1

    PolarisClient._request = tracked
    try:
        async with make_client(url) as c:
            await asyncio.gather(c.get_checkouts(), c.get_holds(), c.get_titles(["2605997"]))
    finally:
        PolarisClient._request = original
    assert peak == 1 and fake.logins == 1


# --------------------------------------------------------------------------- #
# Remaining client paths
# --------------------------------------------------------------------------- #

def test_user_agent_falls_back_when_not_installed(monkeypatch):
    from importlib.metadata import PackageNotFoundError

    from aiopolaris_powerpac import client as client_module

    def missing(_name):
        raise PackageNotFoundError

    monkeypatch.setattr(client_module, "version", missing)
    assert client_module._library_version() == "dev"
    assert client_module._HEADERS["User-Agent"].startswith("aiopolaris-powerpac/")
    assert "personal library account sync" in client_module._HEADERS["User-Agent"]


async def test_login_page_vanishing_after_verification_is_an_error(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        await c.verify_catalog()
        fake.fail["logon.aspx"] = 404
        with pytest.raises(PolarisConnectionError, match="Login page missing"):
            await c.login()


async def test_homepage_link_that_is_not_a_catalog_is_rejected(aiohttp_server):
    from aiohttp import web

    from aiopolaris_powerpac import PolarisNotCatalogError

    async def home(_):
        return web.Response(text='<a href="/polaris/fake/">catalog</a>', content_type="text/html")

    app = web.Application()
    app.router.add_get("/", home)                  # /polaris/... all 404
    server = await aiohttp_server(app)
    async with make_client(str(server.make_url("/"))) as c:
        with pytest.raises(PolarisNotCatalogError, match="not a Polaris PowerPAC catalog"):
            await c.verify_catalog()


async def test_failed_logout_is_ignored(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        await c.get_account()
        fake.fail["logoff"] = 500
        await c.logout()                          # must not raise
        assert not c._logged_in


async def test_session_that_never_validates_is_an_auth_error(catalog_factory):
    fake, url, _ = await catalog_factory(sessions_invalid=True)
    async with make_client(url) as c:
        with pytest.raises(PolarisAuthError, match="Session could not be established"):
            await c.get_checkouts()
    assert fake.login_attempts == 2                # logged in once, then once more, then stopped

    fake2, url2, _ = await catalog_factory(sessions_invalid=True)
    from aiopolaris_powerpac import Checkout

    async with make_client(url2) as c:
        link = Checkout(title="x", due_date=None, details_url="components/ajaxiteminfo.aspx?RecID=1")
        with pytest.raises(PolarisAuthError, match="Session could not be established"):
            await c.get_item_details(link)


async def test_title_info_after_the_catalog_was_already_verified(catalog):
    fake, url, _ = catalog
    async with make_client(url) as c:
        await c.get_account()                      # verifies the catalog as part of login
        before = fake.count("logon.aspx")
        info = await c.get_title_info("1521441", availability=False)
    assert info.copies_owned == 19 and fake.count("logon.aspx") == before   # no second probe


async def test_rows_without_details_links_return_none(catalog):
    from aiopolaris_powerpac import Checkout, Hold, HoldStatus

    _, url, _ = catalog
    async with make_client(url) as c:
        assert await c.get_item_details(Checkout(title="x", due_date=None)) is None
        assert await c.get_request_details(Hold(title="x", status=HoldStatus.ACTIVE, status_text="")) is None


async def test_get_request_details_parses_with_status_overrides(catalog):
    _, url, _ = catalog
    async with make_client(url, status_overrides={"Active": "pending"}) as c:
        hold = (await c.get_account()).holds[1]
        details = await c.get_request_details(hold)
    assert details.placed_date == date(2026, 12, 11) and details.status.value == "pending"


@pytest.mark.parametrize("bad", ["https://catalog.example.org:notaport/polaris", "ftp://catalog.example.org"])
def test_malformed_urls_are_rejected(bad):
    from aiopolaris_powerpac import normalize_catalog_url

    with pytest.raises(ValueError):
        normalize_catalog_url(bad)

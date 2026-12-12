"""Requests-only checks (CheckScope.REQUESTS) between daily full checks."""

import re
from datetime import date, timedelta

import pytest
from fake_catalog import GOOD

from aiopolaris_powerpac import (
    Account,
    Checkout,
    CheckScope,
    Hold,
    HoldStatus,
    ItemDetails,
    PolarisAuthError,
    PolarisClient,
    PolarisConnectionError,
    RequestDetails,
    TitleInfo,
    Tracker,
    run_check,
)

DAY1 = date(2027, 3, 1)


def _hold(status=HoldStatus.ACTIVE, text="Requested", **kw):
    return Hold(title="Wanted", status=status, status_text=text, bib_id="77", hold_id="5",
                details_url="ajaxrequestdetails.aspx?ReqID=5", queue_position=3, queue_length=9, **kw)


def _loan(title="Have", bib="1", rec="1"):
    return Checkout(title=title, due_date=DAY1 + timedelta(days=21), bib_id=bib,
                    details_url=f"ajaxiteminfo.aspx?RecID={rec}")


class ScriptedClient:
    """Returns whatever the test sets in ``checkouts`` / ``holds``; records calls."""

    def __init__(self, checkouts=(), holds=()):
        self.checkouts, self.holds = list(checkouts), list(holds)
        self.calls: list[str] = []
        self.fail: Exception | None = None

    async def get_account(self):
        self.calls.append("account")
        if self.fail:
            raise self.fail
        return Account(list(self.checkouts), list(self.holds))

    async def get_holds(self):
        self.calls.append("holds")
        if self.fail:
            raise self.fail
        return list(self.holds)

    async def get_checkouts(self):
        self.calls.append("checkouts")
        return list(self.checkouts)

    async def get_item_details(self, c):
        self.calls.append(f"item:{c.title}")
        return ItemDetails(checkout_date=DAY1, loaning_branch="Branch B")

    async def get_request_details(self, h):
        self.calls.append(f"request:{h.title}")
        return RequestDetails(placed_date=DAY1 - timedelta(days=30))

    async def get_titles(self, ids, copy_details_for=()):
        self.calls.append("titles")
        return {i: TitleInfo(bib_id=i, author="A") for i in ids}


async def _full_then(client, tracker):
    await run_check(client, tracker, DAY1)
    client.calls.clear()


# --------------------------------------------------------------------------- #
# What a requests check fetches and touches
# --------------------------------------------------------------------------- #

async def test_requests_check_fetches_only_the_requests_page_and_keeps_loans():
    c, t = ScriptedClient([_loan()], [_hold()]), Tracker()
    await _full_then(c, t)
    loans_before = t.to_dict()["loans"]

    c.checkouts = []          # must not matter: the page isn't fetched
    r = await run_check(c, t, DAY1 + timedelta(days=1), scope=CheckScope.REQUESTS)

    assert c.calls == ["holds"]                       # no items out, no titles, no details
    assert r.scope is CheckScope.REQUESTS and r.account.checkouts == []
    assert r.events == [] and len(t.open_loans) == 1  # loan NOT marked returned
    assert t.to_dict()["loans"] == loans_before
    assert t.last_update == DAY1 + timedelta(days=1) and t.last_loans_update == DAY1


async def test_requests_check_records_ready_for_pickup():
    c, t = ScriptedClient([], [_hold()]), Tracker()
    await _full_then(c, t)
    c.holds = [_hold(HoldStatus.READY, "Held", status_date=DAY1, pickup_location="Branch B",
                     pickup_by=DAY1 + timedelta(days=7))]
    r = await run_check(c, t, DAY1, scope="requests")      # plain string works too
    assert [e.type for e in r.events] == ["request_status_changed", "request_ready"]
    assert t.requested(DAY1)[0].key_date == DAY1 + timedelta(days=7)


async def test_requests_check_fetches_details_for_new_requests_only_once():
    c, t = ScriptedClient([], []), Tracker()
    await _full_then(c, t)
    c.holds = [_hold()]
    r = await run_check(c, t, DAY1, scope=CheckScope.REQUESTS)
    assert c.calls == ["holds", "request:Wanted"] and r.details_fetched == 1
    assert [e.type for e in r.events] == ["request_placed"]
    c.calls.clear()
    await run_check(c, t, DAY1, scope=CheckScope.REQUESTS)
    assert c.calls == ["holds"]


async def test_requests_check_can_opt_into_the_title_search():
    c, t = ScriptedClient([], [_hold()]), Tracker()
    await run_check(c, t, DAY1, scope=CheckScope.REQUESTS, fetch_titles=True)
    assert c.calls[-1] == "titles"


# --------------------------------------------------------------------------- #
# A request disappears between full checks
# --------------------------------------------------------------------------- #

async def test_picked_up_request_escalates_and_links_to_the_loan():
    c, t = ScriptedClient([_loan()], [_hold(HoldStatus.READY, "Held")]), Tracker()
    await _full_then(c, t)

    c.holds = []                                       # picked up at noon...
    c.checkouts = [_loan(), _loan("Wanted", bib="77", rec="2")]
    r = await run_check(c, t, DAY1 + timedelta(days=1), scope=CheckScope.REQUESTS)

    assert c.calls == ["holds", "checkouts", "item:Wanted"]   # still no title search
    assert r.scope is CheckScope.FULL and len(r.account.checkouts) == 2
    assert sorted(e.type for e in r.events) == ["checked_out", "request_fulfilled"]
    j = t.checked_out(DAY1 + timedelta(days=1))
    wanted = next(x for x in j if x.title == "Wanted")
    assert wanted.request is not None and wanted.request.outcome == "fulfilled"
    assert t.last_loans_update == DAY1 + timedelta(days=1)


async def test_vanished_request_without_a_loan_ends_after_escalation():
    c, t = ScriptedClient([_loan()], [_hold()]), Tracker()
    await _full_then(c, t)
    c.holds = []
    r = await run_check(c, t, DAY1 + timedelta(days=1), scope=CheckScope.REQUESTS)
    assert c.calls == ["holds", "checkouts"] and r.scope is CheckScope.FULL
    assert [e.type for e in r.events] == ["request_removed"]
    assert len(t.open_loans) == 1                      # unchanged loan stays open


async def test_escalation_also_records_returns_it_now_sees():
    c, t = ScriptedClient([_loan()], [_hold()]), Tracker()
    await _full_then(c, t)
    c.holds, c.checkouts = [], []
    r = await run_check(c, t, DAY1 + timedelta(days=1), scope=CheckScope.REQUESTS)
    assert sorted(e.type for e in r.events) == ["request_removed", "returned"]


# --------------------------------------------------------------------------- #
# Failures and validation
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("err", [PolarisConnectionError("down"), PolarisAuthError("bad")])
async def test_requests_check_failure_leaves_tracker_untouched(err):
    c, t = ScriptedClient([_loan()], [_hold()]), Tracker()
    await _full_then(c, t)
    before = t.to_dict()
    c.fail = err
    with pytest.raises(type(err)):
        await run_check(c, t, DAY1 + timedelta(days=1), scope=CheckScope.REQUESTS)
    assert t.to_dict() == before


async def test_unknown_scope_is_rejected():
    with pytest.raises(ValueError):
        await run_check(ScriptedClient(), Tracker(), DAY1, scope="loans")


def test_tracker_refuses_a_requests_only_update_that_lost_a_request():
    t = Tracker()
    t.update(Account([], [_hold()]), DAY1)
    before = t.to_dict()
    with pytest.raises(ValueError, match="no longer listed"):
        t.update(Account([], []), DAY1, include_loans=False)
    assert t.to_dict() == before
    assert len(t.requests_gone([])) == 1 and t.requests_gone([_hold()]) == []


def test_tracker_requests_only_update_ignores_checkouts():
    t = Tracker()
    t.update(Account([], [_hold()]), DAY1)
    events = t.update(Account([_loan()], [_hold()]), DAY1, include_loans=False)
    assert events == [] and t.loans == {}


# --------------------------------------------------------------------------- #
# "Returned, then listed again" stays tied to full checks
# --------------------------------------------------------------------------- #

def test_return_reverted_still_works_with_requests_checks_in_between():
    t = Tracker()
    d1, d2, d3 = DAY1, DAY1 + timedelta(days=1), DAY1 + timedelta(days=2)
    t.update(Account([_loan()], [_hold()]), d1)
    t.update(Account([], [_hold()]), d2)                       # full: looks returned
    t.update(Account([], [_hold()]), d3, include_loans=False)  # requests check
    events = t.update(Account([_loan()], [_hold()]), d3)        # full: listed again
    assert [e.type for e in events] == ["return_reverted"]
    assert len(t.loans) == 1 and t.open_loans


def test_state_from_before_0_10_uses_last_update_for_loans():
    t = Tracker()
    t.update(Account([_loan()], []), DAY1)
    old = t.to_dict()
    del old["last_loans_update"]
    assert Tracker.from_dict(old).last_loans_update == DAY1
    assert Tracker.from_dict(t.to_dict()).last_loans_update == DAY1


# --------------------------------------------------------------------------- #
# End to end against the fake catalog
# --------------------------------------------------------------------------- #

def _drop_request(html: str, req_id: str) -> str:
    return re.sub(rf"<tr>(?:(?!<tr>).)*?ReqID={req_id}.*?</tr>", "", html, count=1, flags=re.S)


async def test_e2e_requests_check_costs_one_page(catalog):
    fake, url, _ = catalog
    t = Tracker()
    async with PolarisClient(url, *GOOD) as c:
        await run_check(c, t, DAY1)
        before = len(fake.hits)
        fake.requests = fake.requests.replace("<span>Active</span>", "<span>Held</span>", 1)
        r = await run_check(c, t, DAY1, scope=CheckScope.REQUESTS)
    later = fake.hits[before:]
    assert len(later) == 1 and "requests.aspx" in later[0]
    assert "request_ready" in [e.type for e in r.events] and len(t.open_loans) == 7


async def test_e2e_vanished_request_fetches_items_out_too(catalog):
    fake, url, _ = catalog
    t = Tracker()
    async with PolarisClient(url, *GOOD) as c:
        await run_check(c, t, DAY1)
        before = len(fake.hits)
        fake.requests = _drop_request(fake.requests, "50000001")
        r = await run_check(c, t, DAY1, scope=CheckScope.REQUESTS)
    later = fake.hits[before:]
    assert len(later) == 2 and "requests.aspx" in later[0] and "itemsout" in later[1]
    assert r.scope is CheckScope.FULL and [e.type for e in r.events] == ["request_removed"]
    assert len(t.open_requests) == 1 and len(t.open_loans) == 7

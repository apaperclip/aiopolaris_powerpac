"""run_check: order and failure policy, with a stub client."""

from datetime import date

import pytest

from aiopolaris_powerpac import (
    Account,
    Checkout,
    Hold,
    HoldStatus,
    ItemDetails,
    PolarisAuthError,
    PolarisConnectionError,
    PolarisParseError,
    RequestDetails,
    TitleInfo,
    Tracker,
    run_check,
)

TODAY = date(2027, 1, 10)


class StubClient:
    def __init__(self, n_items=2, fail_details=(), fail_titles=None, fail_account=None,
                 fail_requests=None):
        self.n_items, self.fail_details = n_items, set(fail_details)
        self.fail_titles, self.fail_account = fail_titles, fail_account
        self.fail_requests = fail_requests
        self.calls: list[str] = []

    async def get_account(self):
        self.calls.append("account")
        if self.fail_account:
            raise self.fail_account
        cos = [Checkout(title=f"B{i}", due_date=date(2027, 1, 31), bib_id=str(i),
                        details_url=f"ajaxiteminfo.aspx?RecID={i}") for i in range(self.n_items)]
        holds = [Hold(title="H", status=HoldStatus.ACTIVE, status_text="Requested", bib_id="99",
                      hold_id="5", details_url="ajaxrequestdetails.aspx?ReqID=5")]
        return Account(cos, holds)

    async def get_item_details(self, c):
        self.calls.append(f"item:{c.title}")
        if c.title in self.fail_details:
            raise PolarisConnectionError("boom")
        return ItemDetails(checkout_date=date(2027, 1, 1), loaning_branch="Branch B")

    async def get_request_details(self, h):
        self.calls.append("request")
        if self.fail_requests:
            raise self.fail_requests
        return RequestDetails(placed_date=date(2027, 1, 2))

    async def get_titles(self, ids, copy_details_for=()):
        self.calls.append("titles")
        if self.fail_titles:
            raise self.fail_titles
        return {i: TitleInfo(bib_id=i, author="A", copies_owned=3, copies_available=1,
                             current_requests=0) for i in ids}


async def test_full_check_then_details_only_once():
    t, c = Tracker(), StubClient()
    r = await run_check(c, t, TODAY)
    assert c.calls == ["account", "item:B0", "item:B1", "request", "titles"]
    assert sorted(e.type for e in r.events) == ["checked_out", "checked_out", "request_placed"]
    assert (r.details_fetched, r.details_pending, r.warnings) == (3, 0, [])
    c.calls.clear()
    await run_check(c, t, TODAY)
    assert c.calls == ["account", "titles"]           # details never refetched


async def test_failed_details_are_skipped_and_retried():
    t, c = Tracker(), StubClient(fail_details={"B1"})
    r = await run_check(c, t, TODAY)
    assert r.details_pending == 1 and "B1" in r.warnings[0]
    assert len(t.open_loans) == 2                     # loan still recorded
    c.fail_details.clear()
    c.calls.clear()
    await run_check(c, t, TODAY)
    assert c.calls == ["account", "item:B1", "titles"]


async def test_details_cap_spreads_load():
    t, c = Tracker(), StubClient(n_items=5)
    r = await run_check(c, t, TODAY, max_details_per_check=3)
    assert (r.details_fetched, r.details_pending) == (3, 3)
    r = await run_check(c, t, TODAY, max_details_per_check=3)
    assert (r.details_fetched, r.details_pending) == (3, 0)


async def test_title_search_failure_does_not_block_check():
    t, c = Tracker(), StubClient(fail_titles=PolarisParseError("odd page"))
    r = await run_check(c, t, TODAY)
    assert r.titles == {} and "Title search" in r.warnings[0]
    assert len(r.events) == 3


@pytest.mark.parametrize("err", [PolarisConnectionError("down"), PolarisParseError("odd")])
async def test_account_failure_leaves_tracker_untouched(err):
    t = Tracker()
    await run_check(StubClient(), t, TODAY)
    before = t.to_dict()
    with pytest.raises(type(err)):
        await run_check(StubClient(fail_account=err), t, date(2027, 1, 11))
    assert t.to_dict() == before                      # no false "returned"


async def test_auth_errors_always_propagate():
    class AuthFailsOnDetails(StubClient):
        async def get_item_details(self, c):
            raise PolarisAuthError("PIN incorrect")
    with pytest.raises(PolarisAuthError):
        await run_check(AuthFailsOnDetails(), Tracker(), TODAY)


async def test_failed_request_details_are_skipped_with_a_warning():
    t, c = Tracker(), StubClient(fail_requests=PolarisConnectionError("boom"))
    r = await run_check(c, t, TODAY)
    assert r.details_fetched == 2 and r.details_pending == 1
    assert "Request details" in r.warnings[0] and len(t.open_requests) == 1


async def test_auth_error_in_request_details_propagates():
    with pytest.raises(PolarisAuthError):
        await run_check(StubClient(fail_requests=PolarisAuthError("PIN")), Tracker(), TODAY)


async def test_auth_error_in_title_search_propagates():
    with pytest.raises(PolarisAuthError):
        await run_check(StubClient(fail_titles=PolarisAuthError("PIN")), Tracker(), TODAY)


async def test_titles_can_be_skipped_and_zero_budget_defers_all_details():
    t, c = Tracker(), StubClient()
    r = await run_check(c, t, TODAY, fetch_titles=False, max_details_per_check=0)
    assert "titles" not in c.calls and r.details_fetched == 0 and r.details_pending == 3
    assert len(r.events) == 3                    # still tracked without any details

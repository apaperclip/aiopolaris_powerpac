"""Lifecycle tracker scenarios, one simulated daily check at a time."""

import json
from datetime import date, timedelta

from aiopolaris_powerpac import Account, Checkout, Hold, HoldStatus, ItemDetails, RequestDetails, TitleInfo
from aiopolaris_powerpac.tracker import Tracker, item_key, request_key

D0 = date(2026, 12, 1)


def day(n: int) -> date:
    return D0 + timedelta(days=n)


def co(cn="100", title="Book A", due=day(21), renew=2, url="det?id=1"):
    return Checkout(title=title, due_date=due, renewals_left=renew, bib_id=cn, details_url=url,
                    can_renew=renew > 0)


def hold(status, text, cn="100", title="Book A", rid="5001", as_of=None, url="req?id=5001"):
    return Hold(title=title, status=status, status_text=text, bib_id=cn, hold_id=rid,
                status_date=as_of, details_url=url, pickup_location="Branch B")


def types(events):
    return [e.type for e in events]


def roundtrip(t: Tracker) -> Tracker:
    """Every step goes through JSON like Home Assistant's Store would."""
    return Tracker.from_dict(json.loads(json.dumps(t.to_dict())))


def test_request_to_checkout_to_return():
    t = Tracker()
    h = hold(HoldStatus.ACTIVE, "Requested", as_of=day(0))
    acct = Account(checkouts=[], holds=[h])
    assert t.missing_request_details(acct) == [h]
    ev = t.update(acct, day(0), request_details={request_key(h): RequestDetails(
        placed_date=day(0), expiration_date=date(2029, 9, 5))})
    assert types(ev) == ["request_placed"]
    t = roundtrip(t)
    assert t.missing_request_details(acct) == []          # fetched once

    ev = t.update(Account([], [hold(HoldStatus.IN_TRANSIT, "Shipped", as_of=day(2))]), day(2))
    assert types(ev) == ["request_status_changed"]
    ev = t.update(Account([], [hold(HoldStatus.READY, "Held", as_of=day(3))]), day(3))
    assert types(ev) == ["request_status_changed", "request_ready"]
    t = roundtrip(t)

    c = co(due=day(25))
    acct = Account([c], [])
    assert t.missing_item_details(acct) == [c]
    ev = t.update(acct, day(4), item_details={item_key(c): ItemDetails(
        checkout_date=day(4), loaning_branch="Branch B", item_barcode="9000000001")},
        titles={"100": TitleInfo(bib_id="100", author="Author, Sample", isbns=["9780000000001"])})
    assert types(ev) == ["checked_out", "request_fulfilled"]
    (req,) = t.requests.values()
    (loan,) = t.loans.values()
    assert req.outcome == "fulfilled" and req.loan_id == loan.id and loan.request_id == req.id
    assert req.placed_date == day(0) and loan.checkout_date == day(4)
    assert loan.author == "Author, Sample" and loan.isbn == "9780000000001"
    t = roundtrip(t)
    assert t.missing_item_details(acct) == []

    ev = t.update(Account([co(due=day(46), renew=1)], []), day(20))
    assert types(ev) == ["renewed"]
    ev = t.update(Account([], []), day(30))
    assert types(ev) == ["returned"]
    loan = t.loans[loan.id]
    assert loan.returned_on == day(30) and loan.returned_after == day(20)
    assert loan.renewals_used == 1 and loan.due_date == day(46)


def test_request_cancelled_and_expired():
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.ACTIVE, "Requested"),
                          hold(HoldStatus.ACTIVE, "Requested", cn="200", title="B", rid="5002")]), day(0))
    t.update(Account([], [hold(HoldStatus.CANCELLED, "Cancelled", as_of=day(1)),
                          hold(HoldStatus.EXPIRED, "Expired", cn="200", title="B", rid="5002")]), day(1))
    ev = t.update(Account([], []), day(15))
    assert sorted(types(ev)) == ["request_cancelled", "request_expired"]
    assert sorted(r.outcome for r in t.requests.values()) == ["cancelled", "expired"]


def test_request_removed_without_reason():
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.ACTIVE, "Requested")]), day(0))
    ev = t.update(Account([], []), day(1))
    assert types(ev) == ["request_removed"]


def test_checkout_of_same_title_without_hold_ending_does_not_link():
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.ACTIVE, "Requested")]), day(0))
    ev = t.update(Account([co()], [hold(HoldStatus.ACTIVE, "Requested")]), day(1))
    assert types(ev) == ["checked_out"]
    assert next(iter(t.loans.values())).request_id is None


def test_overdue_due_soon_and_recall():
    t = Tracker(due_soon_days=2)
    t.update(Account([co(due=day(5))], []), day(0))
    assert types(t.update(Account([co(due=day(5))], []), day(3))) == ["due_soon"]
    assert types(t.update(Account([co(due=day(5))], []), day(6))) == ["became_overdue"]
    assert types(t.update(Account([co(due=day(5))], []), day(9))) == []   # only once
    loan = next(iter(t.loans.values()))
    assert loan.max_days_overdue == 4
    ev = t.update(Account([co(due=day(8))], []), day(10))
    assert types(ev) == ["renewed"]
    ev = t.update(Account([co(due=day(7))], []), day(11))
    assert types(ev) == ["due_date_changed"]                              # moved earlier: recall


def test_library_correction_reopens_loan():
    t = Tracker()
    t.update(Account([co()], []), day(0), item_details={"det?id=1": ItemDetails(checkout_date=day(0))})
    assert types(t.update(Account([], []), day(1))) == ["returned"]
    ev = t.update(Account([co()], []), day(2), item_details={"det?id=1": ItemDetails(checkout_date=day(0))})
    assert types(ev) == ["return_reverted"]
    assert len(t.loans) == 1 and next(iter(t.loans.values())).is_open


def test_borrowing_again_is_a_new_loan():
    t = Tracker()
    t.update(Account([co()], []), day(0), item_details={"det?id=1": ItemDetails(checkout_date=day(0))})
    t.update(Account([], []), day(10))
    ev = t.update(Account([co(url="det?id=2", due=day(61))], []), day(40),
                  item_details={"det?id=2": ItemDetails(checkout_date=day(40))})
    assert types(ev) == ["checked_out"]
    assert len(t.loans) == 2


def test_two_copies_same_title():
    t = Tracker()
    ev = t.update(Account([co(url="det?id=1"), co(url="det?id=2")], []), day(0))
    assert types(ev) == ["checked_out", "checked_out"]
    ev = t.update(Account([co(url="det?id=2")], []), day(1))
    assert types(ev) == ["returned"]
    assert [x.details_url for x in t.open_loans] == ["det?id=2"]


def test_reused_request_id_gets_new_record():
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.ACTIVE, "Requested")]), day(0))
    t.update(Account([], []), day(1))
    ev = t.update(Account([], [hold(HoldStatus.ACTIVE, "Requested")]), day(5))
    assert types(ev) == ["request_placed"] and len(t.requests) == 2


def test_everything_returned_at_once_is_trusted():
    t = Tracker()
    t.update(Account([co(cn=str(i), title=f"B{i}", url=f"d{i}") for i in range(5)], []), day(0))
    ev = t.update(Account([], []), day(1))
    assert types(ev) == ["returned"] * 5


def test_prune_and_state_version():
    t = Tracker()
    t.update(Account([co()], []), day(0))
    t.update(Account([], []), day(1))
    assert t.prune(before=day(2)) == 1 and not t.loans
    assert t.to_dict()["version"] == 1


def test_journey_unifies_request_and_loan():
    from aiopolaris_powerpac import JourneyState
    t = Tracker()
    h = hold(HoldStatus.ACTIVE, "Requested (as of 12/1/2026)", as_of=day(0))
    h.queue_position, h.queue_length = 1, 1
    t.update(Account([], [h]), day(0), request_details={request_key(h): RequestDetails(placed_date=day(0))})
    t.update(Account([], [hold(HoldStatus.IN_TRANSIT, "Shipped (as of 12/4/2026)", as_of=day(3))]), day(4))
    ready = hold(HoldStatus.READY, "Held (as of 12/5/2026)", as_of=day(4))
    ready.pickup_by = day(11)
    t.update(Account([], [ready]), day(5))

    (j,) = t.journeys(day(5))
    assert j.state is JourneyState.READY and j.is_open
    assert (j.start, j.end) == (day(0), day(11))           # ends at pickup-by while waiting

    c = co(due=day(27))
    t.update(Account([c], []), day(6), item_details={item_key(c): ItemDetails(
        checkout_date=day(6), loaning_branch="Branch B")},
        titles={"100": TitleInfo(bib_id="100", author="Author, Sample")})
    t = roundtrip(t)
    t.update(Account([co(due=day(48), renew=1)], []), day(26))
    t.update(Account([], []), day(40))

    (j,) = t.journeys(day(40))                             # one journey, not two
    assert j.state is JourneyState.RETURNED and not j.is_open
    assert (j.start, j.end) == (day(0), day(40))
    assert j.summary == "Book A / Author, Sample"
    assert [s.kind for s in j.timeline] == [
        "requested", "status", "ready", "checked_out", "renewed", "returned"]
    assert j.wait_days == 4 and j.kept_days == 34
    text = j.description()
    assert "Requested for pickup at Branch B (position 1 of 1)" in text
    assert "Shipped" in text and "Ready for pickup at Branch B, pick up by Dec 12, 2026" in text
    assert "Checked out at Branch B, due Dec 28, 2026" in text
    assert "Renewed: due Dec 28, 2026 → Jan 18, 2027" in text
    assert "Returned (between Dec 27, 2026 and Jan 10, 2027), kept 34 days" in text


def test_journey_states_for_open_and_ended():
    from aiopolaris_powerpac import JourneyState
    t = Tracker()
    t.update(Account([co(due=day(3))], [hold(HoldStatus.ACTIVE, "Requested", cn="200", title="B",
                                              rid="7", url="r7")]), day(0))
    states = {j.title: j.state for j in t.journeys(day(5))}
    assert states == {"Book A": JourneyState.OVERDUE, "B": JourneyState.WAITING}
    t.update(Account([co(due=day(3))], [hold(HoldStatus.CANCELLED, "Cancelled", cn="200", title="B",
                                              rid="7", url="r7", as_of=day(6))]), day(6))
    t.update(Account([co(due=day(3))], []), day(20))
    j = next(j for j in t.journeys(day(20)) if j.title == "B")
    assert j.state is JourneyState.CANCELLED and j.end == day(6)
    assert j.timeline[-1].text == "Request cancelled"
    over = next(j for j in t.journeys(day(20)) if j.title == "Book A")
    assert [s.kind for s in over.timeline] == ["checked_out", "overdue"]
    assert over.timeline[-1].on == day(4)                  # day after due date


def test_prune_keeps_journey_together():
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.READY, "Held")]), day(0))
    t.update(Account([co(due=day(30))], []), day(1))       # request fulfilled day 1
    assert t.prune(before=day(10)) == 0                    # loan still open: request kept
    t.update(Account([], []), day(20))
    assert t.prune(before=day(30)) == 2 and not t.journeys(day(30))


def _stages(j):
    return [(s.state.value, s.start, s.end, s.is_current) for s in j.stages()]


def test_states_and_stages_full_life():
    from aiopolaris_powerpac import JourneyState
    t = Tracker()
    h = hold(HoldStatus.ACTIVE, "Requested (since 12/1/2026)", as_of=day(0))
    t.update(Account([], [h]), day(0), request_details={request_key(h): RequestDetails(placed_date=day(0))})
    t.update(Account([], [hold(HoldStatus.PENDING, "Active (as of 12/26/2026)", as_of=day(25))]), day(25))
    (j,) = t.journeys(day(25))
    assert j.state is JourneyState.COPY_FOUND
    t.update(Account([], [hold(HoldStatus.IN_TRANSIT, "Shipped (as of 12/27/2026)", as_of=day(26))]), day(26))
    assert t.journeys(day(26))[0].state is JourneyState.IN_TRANSIT
    ready = hold(HoldStatus.READY, "Held (as of 12/28/2026)", as_of=day(27))
    ready.pickup_by = day(34)
    t.update(Account([], [ready]), day(27))

    (j,) = t.journeys(day(28))
    assert _stages(j) == [
        ("waiting", day(0), day(24), False),
        ("copy_found", day(25), day(25), False),
        ("in_transit", day(26), day(26), False),
        ("ready", day(27), day(34), True),                 # current: runs to pick-up-by
    ]
    assert j.stages()[-1].text == j.description()           # current span carries live text

    c = co(due=day(51))
    t.update(Account([c], []), day(30), item_details={item_key(c): ItemDetails(checkout_date=day(30))})
    t.update(Account([], []), day(45))
    (j,) = t.journeys(day(45))
    assert _stages(j)[-2:] == [("ready", day(27), day(29), False),
                               ("checked_out", day(30), day(45), False)]   # ends at return


def test_stages_cancelled_request():
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.ACTIVE, "Requested", as_of=day(0))]), day(0))
    t.update(Account([], [hold(HoldStatus.CANCELLED, "Cancelled", as_of=day(5))]), day(5))
    t.update(Account([], []), day(19))
    (j,) = t.journeys(day(19))
    assert _stages(j) == [("waiting", day(0), day(4), False),
                          ("cancelled", day(5), day(5), False)]   # one-day end marker


def test_stages_overdue_then_renewed():
    t = Tracker()
    t.update(Account([co(due=day(5))], []), day(0), item_details={"det?id=1": ItemDetails(checkout_date=day(0))})
    t.update(Account([co(due=day(5))], []), day(8))
    t.update(Account([co(due=day(26))], []), day(9))
    (j,) = t.journeys(day(9))
    assert [s.state.value for s in j.stages()] == ["checked_out", "overdue", "checked_out"]
    assert j.stages()[1].start == day(6) and j.stages()[-1].end == day(26)


def test_suspended_state():
    from aiopolaris_powerpac import JourneyState
    t = Tracker()
    t.update(Account([], [hold(HoldStatus.INACTIVE, "Suspended")]), day(0))
    (j,) = t.journeys(day(0))
    assert j.state is JourneyState.SUSPENDED
    assert j.description().endswith("none while suspended")

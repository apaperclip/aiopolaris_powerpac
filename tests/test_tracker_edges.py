"""Tracker edge cases: missing ids, saved state across versions, unusual journeys."""

import json

import pytest
from test_tracker import co, day, hold, types

from aiopolaris_powerpac import (
    Account,
    Checkout,
    CopyCounts,
    Hold,
    HoldStatus,
    ItemDetails,
    JourneyState,
    RequestDetails,
    TitleInfo,
    Tracker,
    item_key,
    request_key,
)
from aiopolaris_powerpac.tracker import _journey


def test_identity_keys_prefer_the_most_specific_id():
    full = Checkout(title="T", due_date=None, details_url="u", item_id="9", bib_id="1")
    assert item_key(full) == "u"
    assert item_key(Checkout(title="T", due_date=None, item_id="9", bib_id="1")) == "item:9"
    assert item_key(Checkout(title="T", due_date=None, bib_id="1")) == "cn:1"
    assert item_key(Checkout(title="Mixed Case", due_date=None)) == "title:mixed case"
    mk = lambda **kw: Hold(title="Mixed Case", status=HoldStatus.ACTIVE, status_text="", **kw)
    assert request_key(mk(hold_id="5", bib_id="1")) == "req:5"
    assert request_key(mk(bib_id="1")) == "cn:1"
    assert request_key(mk()) == "title:mixed case"


# --------------------------------------------------------------------------- #
# Saved state (Home Assistant Store) across versions
# --------------------------------------------------------------------------- #

def populated() -> Tracker:
    t = Tracker()
    h = hold(HoldStatus.ACTIVE, "Requested (since 12/1/2026)", cn="200", title="Waiting", rid="7", url="r7")
    h.queue_position, h.queue_length = 4, 9
    c = co(due=day(20))
    t.update(Account([c], [h]), day(0),
             item_details={item_key(c): ItemDetails(checkout_date=day(-3), loaning_branch="B")},
             request_details={request_key(h): RequestDetails(placed_date=day(-1))},
             titles={"200": TitleInfo(bib_id="200", copies_owned=5,
                                      copies=CopyCounts(total=5, checked_out=5))})
    return t


def test_empty_or_missing_state_gives_an_empty_tracker():
    for data in (None, {}):
        t = Tracker.from_dict(data)
        assert t.loans == {} and t.requests == {} and t.last_update is None
    assert Tracker().to_dict()["version"] == 1


def test_state_from_a_newer_version_with_unknown_fields_still_loads():
    saved = json.loads(json.dumps(populated().to_dict()))
    clean = json.loads(json.dumps(saved))
    saved["added_later"] = {"x": 1}
    for rec in [*saved["loans"].values(), *saved["requests"].values()]:
        rec["field_from_the_future"] = 123
        for step in rec["timeline"]:
            step["extra"] = True
    assert Tracker.from_dict(saved).to_dict() == clean              # extras dropped, rest intact


def test_state_from_an_older_version_missing_newer_fields_still_works():
    saved = json.loads(json.dumps(populated().to_dict()))
    for rec in saved["loans"].values():
        for key in ("can_renew", "loan_period_days", "copies_owned", "copies_available",
                    "current_requests", "timeline"):
            rec.pop(key)
    for rec in saved["requests"].values():
        for key in ("ready_on", "first_position", "first_position_on", "last_position",
                    "last_position_change_on", "copy_counts", "timeline"):
            rec.pop(key)
    t = Tracker.from_dict(saved)
    account = Account([co(due=day(20))],
                      [hold(HoldStatus.ACTIVE, "Requested", cn="200", title="Waiting", rid="7", url="r7")])
    assert t.update(account, day(1)) == []                         # keeps tracking, no spurious events
    journeys = t.journeys(day(1))
    assert {j.title for j in journeys} == {"Book A", "Waiting"}
    for j in journeys:
        assert j.description() is not None and j.stages() == [] and j.as_row()["id"] == j.id


def test_saved_state_is_pure_json():
    t = populated()
    saved = json.loads(json.dumps(t.to_dict()))
    assert Tracker.from_dict(saved).to_dict() == saved
    assert len(t.open_loans) == 1 and len(t.open_requests) == 1


# --------------------------------------------------------------------------- #
# Records without identifiers
# --------------------------------------------------------------------------- #

def test_loans_without_any_ids_are_matched_by_title():
    t = Tracker()
    first = Checkout(title="No IDs Book", due_date=day(20), renewals_left=1, author="Doe, J")
    assert types(t.update(Account([first], []), day(0))) == ["checked_out"]
    again = Checkout(title="no ids book", due_date=day(20), renewals_left=1)
    assert t.update(Account([again], []), day(1)) == []
    (loan,) = t.loans.values()
    assert loan.author == "Doe, J" and loan.bib_id is None and t.missing_item_details(Account([again], [])) == []
    assert types(t.update(Account([], []), day(2))) == ["returned"]


def test_requests_without_any_ids_are_matched_by_title():
    t = Tracker()
    h = Hold(title="Untracked", status=HoldStatus.ACTIVE, status_text="Requested")
    assert types(t.update(Account([], [h]), day(0))) == ["request_placed"]
    assert t.update(Account([], [h]), day(1)) == []
    assert types(t.update(Account([], []), day(2))) == ["request_removed"]


def test_checkout_without_a_due_date_is_tracked_quietly():
    t = Tracker()
    c = Checkout(title="Undated", due_date=None, bib_id="1", details_url="d")
    assert types(t.update(Account([c], []), day(0))) == ["checked_out"]
    assert t.update(Account([c], []), day(500)) == []              # never overdue, never due soon
    (j,) = t.journeys(day(500))
    row = j.as_row()
    assert j.loan.max_days_overdue == 0 and row["days_until_due"] is None and row["days_overdue"] is None


# --------------------------------------------------------------------------- #
# Live counts
# --------------------------------------------------------------------------- #

def test_copy_counts_follow_the_hold_through_the_queue():
    t = Tracker()
    waiting = hold(HoldStatus.ACTIVE, "Requested")
    counts = TitleInfo(bib_id="100", copies=CopyCounts(total=5, checked_out=5))
    t.update(Account([], [waiting]), day(0), titles={"100": counts})
    (req,) = t.requests.values()
    assert req.copy_counts["checked_out"] == 5
    t.update(Account([], [waiting]), day(1), titles={"100": TitleInfo(bib_id="100")})
    assert req.copy_counts["checked_out"] == 5                     # keep last known while waiting
    t.update(Account([], [hold(HoldStatus.PENDING, "Active (as of 1/1/2027)")]), day(2),
             titles={"100": TitleInfo(bib_id="100")})
    assert req.copy_counts is None                                 # copy found: no longer relevant


# --------------------------------------------------------------------------- #
# Journeys
# --------------------------------------------------------------------------- #

def test_journey_durations_need_their_dates():
    t = Tracker()
    t.update(Account([co()], [hold(HoldStatus.ACTIVE, "Requested", cn="300", title="Hold", rid="8", url="r8")]),
             day(0))
    by_title = {j.title: j for j in t.journeys(day(0))}
    assert (by_title["Book A"].wait_days, by_title["Book A"].shelf_days, by_title["Book A"].kept_days) == (None,) * 3
    assert by_title["Hold"].wait_days is None                      # no Date Placed yet
    t.update(Account([co()], [hold(HoldStatus.ACTIVE, "Requested", cn="300", title="Hold", rid="8", url="r8")]),
             day(1), request_details={"req:8": RequestDetails(placed_date=day(0))})
    assert {j.title: j for j in t.journeys(day(1))}["Hold"].wait_days is None    # still waiting: no end yet


def test_finished_journey_key_date_is_its_end():
    t = Tracker()
    t.update(Account([co()], []), day(0))
    t.update(Account([], []), day(5))
    (j,) = t.journeys(day(5))
    assert j.state is JourneyState.RETURNED and j.key_date == j.end == day(5)


def test_a_journey_needs_a_request_or_a_loan():
    with pytest.raises(ValueError, match="request or a loan"):
        _journey(None, None, day(0))


def test_ready_and_waiting_text_without_optional_details():
    t = Tracker()
    ready = Hold(title="Bare", status=HoldStatus.READY, status_text="Held", bib_id="1", hold_id="9",
                 details_url="r9")
    weird = Hold(title="Odd", status=HoldStatus.UNKNOWN, status_text="Weird thing", bib_id="2", hold_id="10",
                 details_url="r10")
    shelf = hold(HoldStatus.ACTIVE, "Requested", cn="3", title="Shelf", rid="11", url="r11")
    t.update(Account([], [ready, weird, shelf]), day(0),
             titles={"3": TitleInfo(bib_id="3", copies_owned=4, copies_available=1)})
    text = {j.title: j.description() for j in t.journeys(day(0))}
    assert text["Bare"] == "Ready for pickup"
    assert text["Odd"] == "Weird thing\nEstimated ready: unknown"
    assert "Copies: 1 on shelf of 4" in text["Shelf"]


def test_stage_edge_cases():
    t = Tracker()
    c = co()
    d = {"det?id=1": ItemDetails(checkout_date=day(0))}
    t.update(Account([c], []), day(0), item_details=d)
    t.update(Account([], []), day(1))
    t.update(Account([c], []), day(2), item_details=d)             # the library corrected itself
    (j,) = t.journeys(day(2))
    assert [(s.state.value, s.is_current) for s in j.stages()] == [("checked_out", True)]

    t2 = Tracker()
    t2.update(Account([], [hold(HoldStatus.ACTIVE, "Requested", as_of=day(0))]), day(0))
    t2.update(Account([], []), day(3))                              # vanished with no stated reason
    (j2,) = t2.journeys(day(3))
    assert [(s.state.value, s.start, s.end) for s in j2.stages()] == [
        ("waiting", day(0), day(2)), ("removed", day(3), day(3))]


def test_renewal_while_not_overdue_does_not_split_the_journey():
    t = Tracker()
    c = co(due=day(20), renew=2)
    t.update(Account([c], []), day(0), item_details={item_key(c): ItemDetails(checkout_date=day(0))})
    assert types(t.update(Account([co(due=day(41), renew=1)], []), day(10))) == ["renewed"]
    assert types(t.update(Account([co(due=day(30), renew=1)], []), day(11))) == ["due_date_changed"]
    (j,) = t.journeys(day(11))
    assert [(s.state.value, s.start) for s in j.stages()] == [("checked_out", day(0))]


def test_waiting_hold_with_no_copy_information_has_no_copies_line():
    t = Tracker()
    h = hold(HoldStatus.ACTIVE, "Requested", as_of=day(0))
    h.queue_position, h.queue_length = 5, 20
    t.update(Account([], [h]), day(0))
    (j,) = t.journeys(day(0))
    assert j.description() == "Position 5 of 20\nEstimated ready: after a week of tracking"

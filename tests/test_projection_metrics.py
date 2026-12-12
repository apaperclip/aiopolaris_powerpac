"""Projection (estimated ready date) and summary metrics."""

from dataclasses import fields
from datetime import date, timedelta

import pytest

from aiopolaris_powerpac import (
    Account,
    Checkout,
    Hold,
    HoldStatus,
    ItemDetails,
    Metrics,
    ProjectionMethod,
    RequestDetails,
    TitleInfo,
    Tracker,
    project_availability,
    request_key,
    summary,
)
from aiopolaris_powerpac.tracker import Request

D0 = date(2027, 1, 1)


def day(n):
    return D0 + timedelta(days=n)


def req(**kw):
    base = dict(id="r", title="T", status="active", first_seen=D0)
    base.update(kw)
    return Request(**base)


# --------------------------------------------------------------------------- #
# Projection
# --------------------------------------------------------------------------- #

def test_no_queue_estimate_until_a_week_of_observation():
    r = req(queue_position=6, first_position=6, first_position_on=day(0),
            last_position=6, last_position_change_on=day(0), copies_owned=3)
    for d in range(7):
        assert project_availability(r, day(d)) is None, d
    assert project_availability(r, day(7)) is not None
    assert project_availability(r, day(0), min_observation_days=0) is not None


def test_model_reforecast_timeline():
    """Position 6, 3 copies out, 21-day loans, 5-day turnaround."""
    r = req(queue_position=6, first_position=6, first_position_on=day(0),
            last_position=6, last_position_change_on=day(0), copies_owned=3)
    p = project_availability(r, day(7))
    assert p.method is ProjectionMethod.MODEL
    assert p.estimated_date == day(47)                     # 6/3 x 21 + 5
    assert project_availability(r, day(20)).estimated_date == day(47)   # no movement, normal

    model = req(queue_position=3, first_position_on=day(0), last_position_change_on=day(21),
                copies_owned=3)
    assert project_availability(model, day(21)).estimated_date == day(47)   # 21 + 3/3 x 21 + 5
    stalled = project_availability(model, day(50))                          # past estimate
    assert stalled.estimated_date == day(55) and stalled.method is ProjectionMethod.MODEL
    assert project_availability(model, day(51)).estimated_date == day(56)   # slides daily


def test_model_uses_copy_breakdown():
    """Real numbers: position 56 of 56; 87 copies = 63 out, 11 held, 7 in transit, 6 on order."""
    counts = {"total": 87, "available": 0, "checked_out": 63, "held": 11, "in_transit": 7,
              "on_order": 6, "in_processing": 0, "missing": 0, "other": 0}
    r = req(queue_position=56, first_position=56, first_position_on=day(0),
            last_position=56, last_position_change_on=day(0), copies_owned=87, copy_counts=counts)
    p = project_availability(r, day(7))
    assert p.estimated_date == day(24)                     # 56/63 x 21 + 5 = 23.7
    assert p.earliest < p.estimated_date < p.latest
    no_counts = req(queue_position=56, first_position_on=day(0), last_position_change_on=day(0),
                    copies_owned=87)
    assert project_availability(no_counts, day(7)).estimated_date == day(19)   # 56/87: optimistic


def test_observed_rate_and_stalling():
    r = req(queue_position=10, first_position=20, first_position_on=day(0),
            last_position=10, last_position_change_on=day(10), copies_owned=2)
    p = project_availability(r, day(10))                    # 10 moved in 10 days = 1/day
    assert p.method is ProjectionMethod.OBSERVED_RATE
    assert p.estimated_date == day(10 + 10 + 5)
    later = project_availability(r, day(20))                # stalled 10 days: rate halves
    assert later.estimated_date == day(20 + 20 + 5)
    assert later.earliest <= later.estimated_date <= later.latest


@pytest.mark.parametrize("status,method,est", [  # status-based: no observation wait
    ("pending", ProjectionMethod.PENDING, 4),
    ("in_transit", ProjectionMethod.IN_TRANSIT, 2),
])
def test_found_and_shipped(status, method, est):
    p = project_availability(req(status=status, status_date=day(0)), day(0))
    assert p.method is method and p.estimated_date == day(est) and p.days_until == est


def test_late_shipment_is_any_day_now():
    p = project_availability(req(status="in_transit", status_date=day(0)), day(10))
    assert p.estimated_date == day(11) and p.earliest == day(10)


def test_ready_is_actual_and_ended_is_none():
    p = project_availability(req(status="ready", ready_on=day(3)), day(5))
    assert p.method is ProjectionMethod.ACTUAL and p.estimated_date == day(3) and p.days_until == 0
    assert project_availability(req(ended_on=day(1)), day(2)) is None
    assert project_availability(req(status="inactive", queue_position=3), day(0)) is None
    assert project_availability(req(queue_position=None), day(0)) is None


def test_copies_on_shelf():
    r = req(queue_position=1, copies_available=2, copies_owned=5, first_position_on=day(0))
    assert project_availability(r, day(3)) is None                  # still observing
    p = project_availability(r, day(7))
    assert p.method is ProjectionMethod.AVAILABLE_NOW and p.estimated_date == day(12)


# --------------------------------------------------------------------------- #
# Tracker integration: anchors, live counts, loan period, journey end
# --------------------------------------------------------------------------- #

def _hold(pos, status=HoldStatus.ACTIVE, text="Requested", as_of=None):
    h = Hold(title="Book", status=status, status_text=text, bib_id="9", hold_id="77",
             status_date=as_of, details_url="r", pickup_location="Branch B")
    h.queue_position, h.queue_length = pos, 12
    return h


def test_tracker_anchors_and_live_counts():
    t = Tracker()
    title = {"9": TitleInfo(bib_id="9", copies_owned=4, copies_available=0, current_requests=12)}
    t.update(Account([], [_hold(8)]), day(0), titles=title)
    t.update(Account([], [_hold(8)]), day(5), titles=title)
    (r,) = t.requests.values()
    assert (r.first_position, r.first_position_on, r.last_position_change_on) == (8, day(0), day(0))
    t.update(Account([], [_hold(5)]), day(9),
             titles={"9": TitleInfo(bib_id="9", copies_owned=5, copies_available=0, current_requests=9)})
    assert (r.last_position, r.last_position_change_on) == (5, day(9))
    assert (r.copies_owned, r.current_requests) == (5, 9)

    (j,) = t.journeys(day(9))
    assert j.projection is not None and j.projection.method is ProjectionMethod.OBSERVED_RATE
    assert j.end == j.projection.estimated_date          # calendar event runs to the estimate


def test_loan_period_seed_learned_from_my_checkouts():
    t = Tracker()
    assert t.typical_loan_period_days() == 21                       # default until measured
    c = Checkout(title="A", due_date=day(14), bib_id="1", details_url="d1")
    t.update(Account([c], []), day(0), item_details={"d1": ItemDetails(checkout_date=day(0))})
    assert t.loans[next(iter(t.loans))].loan_period_days == 14
    assert t.typical_loan_period_days() == 14
    r = req(queue_position=2, first_position_on=day(0), last_position_change_on=day(0), copies_owned=1)
    assert t.project(r, day(7)).estimated_date == day(2 * 14 + 5)   # 2/1 copies x 14 + 5


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #

def test_summary_metrics():
    t = Tracker()
    h = _hold(1, HoldStatus.ACTIVE, "Requested", as_of=day(0))
    t.update(Account([], [h]), day(0), request_details={request_key(h): RequestDetails(placed_date=day(0))})
    t.update(Account([], [_hold(1, HoldStatus.READY, "Held", as_of=day(6))]), day(6))
    c = Checkout(title="Book", due_date=day(29), bib_id="9", details_url="d")
    t.update(Account([c], []), day(8), item_details={"d": ItemDetails(checkout_date=day(8))})
    late = Checkout(title="Late", due_date=day(10), bib_id="2", details_url="d2")
    t.update(Account([c, late], []), day(9), item_details={"d2": ItemDetails(checkout_date=day(9))})
    t.update(Account([late], []), day(20))                        # Book returned, Late overdue

    m = summary(t, day(20))
    assert (m.checked_out, m.overdue, m.books_returned, m.requests_fulfilled) == (1, 1, 1, 1)
    assert m.avg_wait_days == 6.0 and m.avg_shelf_days == 2.0 and m.avg_kept_days == 12.0
    assert m.on_time_percent == 100.0 and m.renewals_per_book == 0.0
    assert m.next_due_date == day(10)
    assert summary(t, day(20), since=day(25)).books_returned == 0


def test_metrics_are_home_assistant_types():
    """Every metric is int, float, date or None -- usable as a sensor state."""
    m = summary(Tracker(), D0)
    for f in fields(Metrics):
        v = getattr(m, f.name)
        assert v is None or type(v) in (int, float, date), f.name


def test_waiting_journey_description_shows_copies_and_estimate():
    from aiopolaris_powerpac import CopyCounts
    t = Tracker()
    h = _hold(56)
    h.queue_length = 56
    copies = CopyCounts(total=87, checked_out=63, held=11, in_transit=7, on_order=6)
    title = {"9": TitleInfo(bib_id="9", copies_owned=87, copies_available=0, copies=copies)}
    t.update(Account([], [h]), day(0), titles=title)
    h7 = _hold(56)
    h7.queue_length = 56
    t.update(Account([], [h7]), day(7), titles=title)
    (j,) = t.journeys(day(7))
    assert j.description() == (
        "Position 56 of 56\n"
        "Copies: 0 on shelf, 63 checked out\n"
        "Estimated ready: Jan 25, 2027 (Jan 17, 2027 – Feb 3, 2027)")  # noqa: RUF001
    (j0,) = t.journeys(day(3))                               # first week: no estimate yet
    assert j0.description().endswith("Estimated ready: after a week of tracking")
    assert copies.summary() == "87 copies: 63 checked out, 11 held, 7 in transit, 6 on order"


def test_copy_found_description_drops_position():
    t = Tracker()
    t.update(Account([], [_hold(1, HoldStatus.PENDING, "Active (as of 1/1/2027)", as_of=day(0))]), day(0))
    (j,) = t.journeys(day(0))
    assert j.description() == "Active\nEstimated ready: Jan 5, 2027 (Jan 3, 2027 – Jan 8, 2027)"  # noqa: RUF001


@pytest.mark.parametrize("status,text,expected", [
    (HoldStatus.PENDING, "Active (as of 1/1/2027)", "Active\nEstimated ready: Jan 5, 2027"),
    (HoldStatus.IN_TRANSIT, "Shipped (as of 1/1/2027)", "Shipped\nEstimated ready: Jan 3, 2027"),
    (HoldStatus.INACTIVE, "Suspended", "Suspended\nEstimated ready: none while suspended"),
])
def test_description_after_copy_found(status, text, expected):
    t = Tracker()
    t.update(Account([], [_hold(1, status, text, as_of=day(0))]), day(0))
    (j,) = t.journeys(day(0))
    assert j.description().startswith(expected)


def test_held_shows_pickup_details():
    t = Tracker()
    ready = _hold(1, HoldStatus.READY, "Held (as of 1/1/2027)", as_of=day(0))
    ready.pickup_by = day(7)
    t.update(Account([], [ready]), day(0))
    (j,) = t.journeys(day(0))
    assert j.state.value == "ready" and j.end == day(7)
    assert j.description() == "Ready for pickup at Branch B\nPick up by Jan 8, 2027"

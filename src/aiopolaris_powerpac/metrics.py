"""Summary metrics over the tracker's journeys.

Every value is a Home Assistant friendly type: ``int`` counts, ``float``
day averages (unit: d), ``float`` percentage, or ``None`` when there's no
data yet (shown as "Unknown").
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from statistics import mean, median

from .tracker import WAITING_STATES, JourneyState, Tracker


@dataclass(frozen=True)
class Metrics:
    # current counts
    checked_out: int
    overdue: int
    requests_waiting: int               # waiting, copy found, in transit or suspended
    requests_ready: int
    # history (finished journeys in the window)
    books_returned: int
    requests_fulfilled: int
    requests_ended_unfilled: int        # cancelled / expired / unclaimed / not supplied / removed
    avg_wait_days: float | None         # requested -> ready
    median_wait_days: float | None
    avg_shelf_days: float | None        # ready -> checked out
    avg_kept_days: float | None         # checked out -> returned
    median_kept_days: float | None
    on_time_percent: float | None       # returned without ever being overdue
    renewals_per_book: float | None
    # next things coming up
    next_due_date: date | None
    next_ready_estimate: date | None


def _avg(xs: list[int]) -> float | None:
    return round(mean(xs), 1) if xs else None


def _med(xs: list[int]) -> float | None:
    return float(median(xs)) if xs else None


def summary(tracker: Tracker, today: date, *, since: date | None = None) -> Metrics:
    """Metrics for current state plus journeys that ended on/after ``since``."""
    js = tracker.journeys(today)
    in_window = [j for j in js if not j.is_open and (since is None or j.end >= since)]

    waits = [j.wait_days for j in in_window if j.wait_days is not None]
    shelf = [j.shelf_days for j in in_window if j.shelf_days is not None]
    returned = [j for j in in_window if j.state is JourneyState.RETURNED]
    kept = [j.kept_days for j in returned if j.kept_days is not None]
    loans_done = [j.loan for j in returned if j.loan]
    unfilled = {JourneyState.CANCELLED, JourneyState.EXPIRED, JourneyState.UNCLAIMED,
                JourneyState.NOT_SUPPLIED, JourneyState.REMOVED}

    open_loans = [j for j in js if j.is_open and j.loan]
    estimates = [j.projection.estimated_date for j in js
                 if j.is_open and j.state in WAITING_STATES and j.projection]

    return Metrics(
        checked_out=len(open_loans),
        overdue=sum(j.state is JourneyState.OVERDUE for j in open_loans),
        requests_waiting=sum(j.state in WAITING_STATES for j in js),
        requests_ready=sum(j.state is JourneyState.READY for j in js),
        books_returned=len(returned),
        requests_fulfilled=sum(1 for j in in_window if j.request and j.loan),
        requests_ended_unfilled=sum(j.state in unfilled for j in in_window),
        avg_wait_days=_avg(waits),
        median_wait_days=_med(waits),
        avg_shelf_days=_avg(shelf),
        avg_kept_days=_avg(kept),
        median_kept_days=_med(kept),
        on_time_percent=(round(100 * sum(x.max_days_overdue == 0 for x in loans_done) / len(loans_done), 1)
                         if loans_done else None),
        renewals_per_book=(round(mean(x.renewals_used for x in loans_done), 2) if loans_done else None),
        next_due_date=min((j.loan.due_date for j in open_loans if j.loan and j.loan.due_date),
                          default=None),
        next_ready_estimate=min(estimates, default=None),
    )

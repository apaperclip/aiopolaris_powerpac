"""Estimate when a requested book will be ready for pickup.

All outputs are Home Assistant friendly: one ``date`` (the estimate), whole
``int`` days, two ``date`` bounds (for attributes) and a fixed-value method.

Recomputed on every check from current values, so it reforecasts as the
queue position, copy counts and status change -- or don't change:

* the model estimate is anchored to when your position last changed, so a
  normal wait doesn't push it later; once that date passes with no movement,
  it slides later one day at a time;
* the observed-rate estimate uses your actual progress since the hold was
  first seen, so stalling lowers the rate and pushes the estimate out;
* queue-based estimates start only after a week of observation (configurable).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Protocol

from .models import HoldStatus

DEFAULT_TURNAROUND_DAYS = 5      # return -> shelved -> pulled -> shipped -> held
IN_TRANSIT_DAYS = (1, 2, 4)      # earliest, estimate, latest after "Shipped"
PENDING_DAYS = (2, 4, 7)         # after "item found" (Polaris Pending / this catalog's "Active")
MIN_OBSERVATION_DAYS = 7         # watch a request this long before estimating from the queue


class ProjectionMethod(StrEnum):
    ACTUAL = "actual"                  # already ready: the real date
    IN_TRANSIT = "in_transit"
    PENDING = "pending"                # a copy has been found
    AVAILABLE_NOW = "available_now"    # enough copies on the shelf for your position
    OBSERVED_RATE = "observed_rate"    # from your own queue progress
    MODEL = "model"                    # from position, copies out and loan period


@dataclass(frozen=True)
class Projection:
    estimated_date: date
    days_until: int
    earliest: date
    latest: date
    method: ProjectionMethod


class _RequestLike(Protocol):
    status: str
    status_date: date | None
    ready_on: date | None
    ended_on: date | None
    first_seen: date | None
    queue_position: int | None
    first_position: int | None
    first_position_on: date | None
    last_position_change_on: date | None
    copies_owned: int | None
    copies_available: int | None
    copy_counts: dict[str, int] | None


def _make(today: date, est: date, lo: date, hi: date, method: ProjectionMethod) -> Projection:
    est = max(est, today)
    lo = max(min(lo, est), today)
    hi = max(hi, est)
    return Projection(est, (est - today).days, lo, hi, method)


def project_availability(
    req: _RequestLike,
    today: date,
    *,
    loan_period_days: int = 21,
    turnaround_days: int = DEFAULT_TURNAROUND_DAYS,
    min_observation_days: int = MIN_OBSERVATION_DAYS,
) -> Projection | None:
    """Estimated ready date for an open request, or None if it can't be estimated (yet).

    Status-based answers (held, shipped, copy found) are returned straight
    away: they come from the catalog, not from queue data. Queue-based
    estimates wait until the request has been watched for
    ``min_observation_days``, so they rest on a week of position, copy and
    request counts rather than a single day.
    """
    if req.ended_on is not None:
        return None
    status = HoldStatus(req.status)
    since = req.status_date or today

    if status is HoldStatus.READY:
        ready = req.ready_on or since
        return Projection(ready, max((ready - today).days, 0), ready, ready, ProjectionMethod.ACTUAL)
    if status is HoldStatus.IN_TRANSIT:
        lo, mid, hi = (since + timedelta(days=d) for d in IN_TRANSIT_DAYS)
        if mid < today:  # running late: any day now
            lo, mid, hi = today, today + timedelta(days=1), today + timedelta(days=IN_TRANSIT_DAYS[2])
        return _make(today, mid, lo, hi, ProjectionMethod.IN_TRANSIT)
    if status is HoldStatus.PENDING:
        lo, mid, hi = (since + timedelta(days=d) for d in PENDING_DAYS)
        if mid < today:
            lo, mid, hi = today, today + timedelta(days=2), today + timedelta(days=PENDING_DAYS[2])
        return _make(today, mid, lo, hi, ProjectionMethod.PENDING)
    if status is not HoldStatus.ACTIVE:
        return None  # inactive/suspended or unknown: no meaningful estimate

    pos = req.queue_position
    if not pos:
        return None
    watched_since = req.first_position_on or req.first_seen
    if watched_since is None or (today - watched_since).days < min_observation_days:
        return None  # not enough observation yet
    t = timedelta(days=turnaround_days)

    # Copies on the shelf / being lent right now, and copies that will come back.
    counts = req.copy_counts
    if counts:
        available = counts.get("available", 0)
        out = counts.get("checked_out", 0)          # excludes on order, processing, missing
    else:
        available = req.copies_available or 0
        out = (req.copies_owned or 1) - available
    out = max(out, 1)

    if available >= pos:
        return _make(today, today + t, today + timedelta(days=PENDING_DAYS[0]),
                     today + 2 * t, ProjectionMethod.AVAILABLE_NOW)

    # Observed rate: positions moved per day since first seen (stalling lowers it).
    if req.first_position and req.first_position_on:
        elapsed = (today - req.first_position_on).days
        moved = req.first_position - pos
        if elapsed >= min_observation_days and moved > 0:
            rate = moved / elapsed
            days = math.ceil(pos / rate) + turnaround_days
            return _make(
                today, today + timedelta(days=days),
                today + timedelta(days=math.ceil(pos / (rate * 1.5)) + turnaround_days),
                today + timedelta(days=math.ceil(pos / (rate * 0.67)) + turnaround_days),
                ProjectionMethod.OBSERVED_RATE,
            )

    # Model: checked-out copies come back spread over about one loan period, and
    # each goes to the next person in line (renewals are blocked while people
    # wait). You need the (position - on shelf)-th returned copy. Anchored to
    # when your position last changed.
    need = pos - available
    wait = need / out * loan_period_days
    anchor = req.last_position_change_on or req.first_seen or today
    est = anchor + timedelta(days=round(wait) + turnaround_days)
    lo = anchor + timedelta(days=round(wait * 0.6) + turnaround_days)
    hi = anchor + timedelta(days=round(wait * 1.5) + turnaround_days)
    if est < today:  # later than predicted with no movement: slide out
        est, hi = today + t, max(hi, today + 2 * t)
    return _make(today, est, lo, hi, ProjectionMethod.MODEL)

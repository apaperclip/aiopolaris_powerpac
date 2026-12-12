"""Lifecycle tracker: turn daily account snapshots into loan/request records + events.

Records hold *current* values only (plus first/last seen and outcome).
Change history lives in Home Assistant: every change produces an event, and
the integration's entities record state changes.

The library catalog is the source of truth. Each successful check is taken at
face value: anything no longer listed has ended (returned / fulfilled /
cancelled ...). If a page fails to load or parse, don't call ``update`` for
that check at all.

The tracker is pure (no I/O). The caller persists ``to_dict()`` and passes it
back next time, e.g. via Home Assistant's ``Store``.

Typical cycle::

    tracker = Tracker.from_dict(saved)
    account = await client.get_account()
    item_details = {item_key(c): await client.get_item_details(c)
                    for c in tracker.missing_item_details(account)}
    request_details = {request_key(h): await client.get_request_details(h)
                       for h in tracker.missing_request_details(account)}
    titles = await client.get_titles(tracker.bib_ids(account))
    events = tracker.update(account, today, item_details=item_details,
                            request_details=request_details, titles=titles)
    save(tracker.to_dict())
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import date, timedelta
from enum import StrEnum
from typing import Any

from .models import (
    Account,
    Checkout,
    Hold,
    HoldStatus,
    ItemDetails,
    RequestDetails,
    TitleInfo,
)
from .projection import (
    DEFAULT_TURNAROUND_DAYS,
    MIN_OBSERVATION_DAYS,
    Projection,
    project_availability,
)

STATE_VERSION = 1

class RequestOutcome(StrEnum):
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    UNCLAIMED = "unclaimed"
    NOT_SUPPLIED = "not_supplied"
    REMOVED = "removed"          # left the list with no stated reason


class EventType(StrEnum):
    CHECKED_OUT = "checked_out"
    RENEWED = "renewed"
    DUE_DATE_CHANGED = "due_date_changed"
    DUE_SOON = "due_soon"
    BECAME_OVERDUE = "became_overdue"
    RETURNED = "returned"
    RETURN_REVERTED = "return_reverted"
    REQUEST_PLACED = "request_placed"
    REQUEST_STATUS_CHANGED = "request_status_changed"
    REQUEST_READY = "request_ready"
    REQUEST_FULFILLED = "request_fulfilled"
    REQUEST_CANCELLED = "request_cancelled"
    REQUEST_EXPIRED = "request_expired"
    REQUEST_UNCLAIMED = "request_unclaimed"
    REQUEST_NOT_SUPPLIED = "request_not_supplied"
    REQUEST_REMOVED = "request_removed"


# Request outcomes when a hold leaves the Requests page.
_ENDED_BY_STATUS = {
    HoldStatus.CANCELLED: RequestOutcome.CANCELLED,
    HoldStatus.EXPIRED: RequestOutcome.EXPIRED,
    HoldStatus.UNCLAIMED: RequestOutcome.UNCLAIMED,
    HoldStatus.NOT_SUPPLIED: RequestOutcome.NOT_SUPPLIED,
}

DEFAULT_LOAN_PERIOD_DAYS = 21


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #

def item_key(c: Checkout) -> str:
    """Stable per-copy key for a checkout row (used for details lookups)."""
    if c.details_url:
        return c.details_url
    if c.item_id:
        return f"item:{c.item_id}"
    if c.bib_id:
        return f"cn:{c.bib_id}"
    return f"title:{c.title.lower()}"


def request_key(h: Hold) -> str:
    if h.hold_id:
        return f"req:{h.hold_id}"
    if h.bib_id:
        return f"cn:{h.bib_id}"
    return f"title:{h.title.lower()}"


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #

def _d(v: Any) -> date | None:
    return date.fromisoformat(v) if isinstance(v, str) else v


class StepKind(StrEnum):
    """One step in a book's lifecycle (request -> loan -> return)."""

    REQUESTED = "requested"
    STATUS = "status"              # request status change (active, shipped, ...)
    READY = "ready"                # held for pickup
    REQUEST_ENDED = "request_ended"  # cancelled / expired / unclaimed / not_supplied / removed
    CHECKED_OUT = "checked_out"
    RENEWED = "renewed"
    DUE_CHANGED = "due_changed"    # due date moved earlier (recall) or otherwise changed
    OVERDUE = "overdue"
    RETURNED = "returned"
    RETURN_REVERTED = "return_reverted"


@dataclass
class Step:
    on: date
    kind: str            # StepKind value
    text: str            # human-readable, e.g. "Shipped", "Renewed: due Jan 6 → Jan 27"
    status: str | None = None   # HoldStatus value, for STATUS steps


@dataclass
class Loan:
    id: str
    title: str
    bib_id: str | None = None
    details_url: str | None = None
    author: str | None = None
    isbn: str | None = None
    format: str | None = None
    call_number: str | None = None
    owning_library: str | None = None
    loaning_branch: str | None = None
    item_barcode: str | None = None
    checkout_date: date | None = None        # from Item Details (catalog)
    first_seen: date | None = None
    last_seen: date | None = None
    due_date: date | None = None
    renewals_left: int | None = None
    can_renew: bool | None = None            # live: row had a renew checkbox
    renewals_used: int = 0
    max_days_overdue: int = 0
    loan_period_days: int | None = None      # first due date - checkout date (internal seed)
    copies_owned: int | None = None          # live, from the title search
    copies_available: int | None = None
    current_requests: int | None = None
    returned_on: date | None = None          # first check where it was gone
    request_id: str | None = None            # request this loan fulfilled
    details_fetched: bool = False
    timeline: list[Step] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.returned_on is None

    @property
    def returned_after(self) -> date | None:
        """Returned some time after this date (last check it was still out)."""
        return self.last_seen if self.returned_on else None


@dataclass
class Request:
    id: str
    title: str
    key: str = ""                            # request_key(); reused ids get new records
    bib_id: str | None = None
    hold_id: str | None = None
    details_url: str | None = None
    author: str | None = None
    isbn: str | None = None
    format: str | None = None
    pickup_location: str | None = None
    placed_date: date | None = None          # "Date Placed" (catalog)
    activation_date: date | None = None
    expiration_date: date | None = None
    first_seen: date | None = None
    last_seen: date | None = None
    status: str = HoldStatus.UNKNOWN.value
    status_text: str = ""
    status_date: date | None = None
    queue_position: int | None = None
    queue_length: int | None = None
    pickup_by: date | None = None
    ready_on: date | None = None             # date status became Held
    first_position: int | None = None        # queue position when first seen...
    first_position_on: date | None = None    # ...and when
    last_position: int | None = None         # latest queue position...
    last_position_change_on: date | None = None  # ...and when it last changed
    copy_counts: dict[str, int] | None = None    # live per-copy breakdown (CopyCounts.as_dict)
    copies_owned: int | None = None          # live, from the title search
    copies_available: int | None = None
    current_requests: int | None = None
    ended_on: date | None = None
    outcome: str | None = None               # RequestOutcome value
    loan_id: str | None = None
    details_fetched: bool = False
    timeline: list[Step] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.ended_on is None


@dataclass
class Event:
    type: EventType
    on: date
    record_id: str
    title: str
    data: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# (De)serialisation
# --------------------------------------------------------------------------- #

def _jsonable(v: Any) -> Any:
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    return v


_DATE_FIELDS = {"on", "due_date", "checkout_date", "first_seen", "last_seen", "returned_on",
                "placed_date", "activation_date", "expiration_date", "status_date",
                "pickup_by", "ended_on", "ready_on", "first_position_on",
                "last_position_change_on"}


def _load(cls: type[Any], data: dict[str, Any]) -> Any:
    names = {f.name for f in fields(cls)}
    kw: dict[str, Any] = {}
    for k, v in data.items():
        if k not in names:
            continue
        if k == "timeline":
            v = [_load(Step, x) for x in v]
        elif k in _DATE_FIELDS:
            v = _d(v)
        kw[k] = v
    return cls(**kw)


# --------------------------------------------------------------------------- #
# Timeline helpers
# --------------------------------------------------------------------------- #

def fmt_date(d: date | None) -> str:
    return f"{d:%b} {d.day}, {d.year}" if d else "?"


def _label(status_text: str, status: str) -> str:
    """"Shipped (as of 12/14/2026)" -> "Shipped"."""
    label = status_text.split("(")[0].split("[")[0].strip()
    return label or status.replace("_", " ").capitalize()


def _add_step(rec: Loan | Request, on: date, kind: StepKind, text: str,
              status: str | None = None) -> None:
    rec.timeline.append(Step(on, kind.value, text, status))


def _step(rec: Loan | Request, kind: StepKind) -> Step | None:
    return next((s for s in rec.timeline if s.kind == kind.value), None)


def _checkout_text(loan: Loan) -> str:
    where = f" at {loan.loaning_branch}" if loan.loaning_branch else ""
    return f"Checked out{where}, due {fmt_date(loan.due_date)}"


def _requested_text(req: Request) -> str:
    where = f" for pickup at {req.pickup_location}" if req.pickup_location else ""
    pos = (f" (position {req.queue_position} of {req.queue_length})"
           if req.queue_position and req.queue_length else "")
    return f"Requested{where}{pos}"


def _ready_text(req: Request) -> str:
    where = f" at {req.pickup_location}" if req.pickup_location else ""
    by = f", pick up by {fmt_date(req.pickup_by)}" if req.pickup_by else ""
    return f"Ready for pickup{where}{by}"


# --------------------------------------------------------------------------- #
# Journey: one book, request -> loan -> return, as a single record
# --------------------------------------------------------------------------- #

class JourneyState(StrEnum):
    """Where a book is in its lifecycle. Fixed values (HA enum sensor options)."""

    WAITING = "waiting"            # in line for a copy
    COPY_FOUND = "copy_found"      # a copy has been found for you
    IN_TRANSIT = "in_transit"      # on its way to your pickup library
    SUSPENDED = "suspended"        # request paused
    READY = "ready"                # held for pickup
    CHECKED_OUT = "checked_out"
    OVERDUE = "overdue"
    RETURNED = "returned"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    UNCLAIMED = "unclaimed"
    NOT_SUPPLIED = "not_supplied"
    REMOVED = "removed"


# Request statuses -> journey state while the request is open.
_STATE_FOR_STATUS = {
    HoldStatus.ACTIVE.value: JourneyState.WAITING,
    HoldStatus.UNKNOWN.value: JourneyState.WAITING,
    HoldStatus.PENDING.value: JourneyState.COPY_FOUND,
    HoldStatus.IN_TRANSIT.value: JourneyState.IN_TRANSIT,
    HoldStatus.INACTIVE.value: JourneyState.SUSPENDED,
    HoldStatus.READY.value: JourneyState.READY,
    # Ended but still listed by the catalog (e.g. cancelled requests stay ~14 days)
    HoldStatus.CANCELLED.value: JourneyState.CANCELLED,
    HoldStatus.EXPIRED.value: JourneyState.EXPIRED,
    HoldStatus.UNCLAIMED.value: JourneyState.UNCLAIMED,
    HoldStatus.NOT_SUPPLIED.value: JourneyState.NOT_SUPPLIED,
}
WAITING_STATES = {JourneyState.WAITING, JourneyState.COPY_FOUND, JourneyState.IN_TRANSIT,
                   JourneyState.SUSPENDED}
_END_STATES = {JourneyState.CANCELLED, JourneyState.EXPIRED, JourneyState.UNCLAIMED,
               JourneyState.NOT_SUPPLIED, JourneyState.REMOVED}


@dataclass
class Stage:
    """One span of a journey in a single state (e.g. for a calendar entry per stage)."""

    state: JourneyState
    start: date
    end: date            # inclusive
    text: str
    is_current: bool


@dataclass
class Journey:
    """Unified per-book view. Maps 1:1 to a calendar event.

    ``start``/``end`` are inclusive dates. ``end`` is the expected end for an
    ongoing journey (due date, pickup-by date) or the actual end.
    """

    id: str
    title: str
    author: str | None
    isbn: str | None
    bib_id: str | None
    state: JourneyState
    start: date
    end: date
    is_open: bool
    timeline: list[Step]
    request: Request | None
    loan: Loan | None
    projection: Projection | None = None   # estimated ready date (open requests)
    as_of: date | None = None              # the "today" this view was built for

    @property
    def key_date(self) -> date | None:
        """The one date a list shows for this book.

        Checked out / overdue: due date. Ready: pick-up-by. Waiting, copy found,
        in transit: estimated ready date (None until there is an estimate).
        Finished: the end date.
        """
        if self.loan and self.is_open:
            return self.loan.due_date
        r = self.request
        if r and self.is_open:
            if self.state is JourneyState.READY:
                return r.pickup_by or r.ready_on
            return self.projection.estimated_date if self.projection else None
        return self.end

    def as_row(self) -> dict[str, Any]:
        """Flat, JSON-safe dict of everything a list row needs.

        For sensor attributes, action responses and dashboard tables. Dates
        are ISO strings; keys that don't apply are present with ``None``.
        """
        today = self.as_of or date.today()
        loan, r, p = self.loan, self.request, self.projection
        days_until_due = (loan.due_date - today).days if loan and loan.due_date else None
        counts = r.copy_counts if r else None
        row: dict[str, Any] = _jsonable({
            "id": self.id,
            "title": self.title,
            "author": self.author,
            "isbn": self.isbn,
            "bib_id": self.bib_id,
            "state": self.state.value,
            "is_open": self.is_open,
            "key_date": self.key_date,
            "start": self.start,
            "end": self.end,
            # loan
            "checkout_date": loan.checkout_date if loan else None,
            "due_date": loan.due_date if loan else None,
            "days_until_due": days_until_due if loan and loan.is_open else None,
            "days_overdue": max(-days_until_due, 0) if loan and loan.is_open and days_until_due is not None else None,
            "renewals_left": loan.renewals_left if loan else None,
            "can_renew": loan.can_renew if loan else None,
            "renewals_used": loan.renewals_used if loan else None,
            "loaning_branch": loan.loaning_branch if loan else None,
            "returned_on": loan.returned_on if loan else None,
            # request
            "placed_date": r.placed_date if r else None,
            "status_text": _label(r.status_text, r.status) if r else None,
            "status_date": r.status_date if r else None,
            "position": r.queue_position if r and r.is_open else None,
            "queue_length": r.queue_length if r and r.is_open else None,
            "pickup_location": r.pickup_location if r else None,
            "pickup_by": r.pickup_by if r and r.is_open else None,
            "ready_on": r.ready_on if r else None,
            "expiration_date": r.expiration_date if r else None,
            "outcome": r.outcome if r else None,
            # forecast
            "estimated_ready": p.estimated_date if p else None,
            "estimated_earliest": p.earliest if p else None,
            "estimated_latest": p.latest if p else None,
            "estimate_method": p.method.value if p else None,
            # title-level counts (live)
            "copies_on_shelf": counts.get("available") if counts else None,
            "copies_checked_out": counts.get("checked_out") if counts else None,
            "current_requests": (loan.current_requests if loan else r.current_requests if r else None),
        })
        return row

    @property
    def summary(self) -> str:
        return f"{self.title} / {self.author}" if self.author else self.title

    def description(self) -> str:
        """Calendar text.

        Waiting for a copy: only what sets your place and the estimate
        (position, copies on shelf / checked out, estimated ready date).
        Ready: where and by when to pick it up.
        Everything else: the dated timeline.
        """
        if self.state in WAITING_STATES and self.request:
            return _waiting_text(self.request, self.projection)
        if self.state is JourneyState.READY and self.request:
            r = self.request
            lines = ["Ready for pickup" + (f" at {r.pickup_location}" if r.pickup_location else "")]
            if r.pickup_by:
                lines.append(f"Pick up by {fmt_date(r.pickup_by)}")
            return "\n".join(lines)
        return "\n".join(f"{fmt_date(s.on)}: {s.text}" for s in self.timeline)

    def stages(self) -> list[Stage]:
        """The journey split into consecutive spans, one per state.

        Boundaries come from the dated steps: requested, each status change,
        ready, checked out, overdue, renewed (ends an overdue span), returned
        or request ended. The current span ends at ``self.end`` (due date,
        pick-up-by or estimate) and carries the current ``description()``.
        A request that ended unfilled gets a final one-day span (cancelled ...).
        """
        marks: list[tuple[date, JourneyState, str]] = []
        terminal: date | None = None
        current: JourneyState | None = None
        for st in self.timeline:
            new: JourneyState | None = None
            kind = st.kind
            if kind == StepKind.REQUESTED:
                new = JourneyState.WAITING
            elif kind == StepKind.STATUS:
                new = _STATE_FOR_STATUS.get(st.status or "", JourneyState.WAITING)
            elif kind == StepKind.READY:
                new = JourneyState.READY
            elif kind == StepKind.CHECKED_OUT:
                new = JourneyState.CHECKED_OUT
            elif kind == StepKind.OVERDUE:
                new = JourneyState.OVERDUE
            elif kind == StepKind.RENEWED and current is JourneyState.OVERDUE:
                new = JourneyState.CHECKED_OUT
            elif kind in (StepKind.RETURNED, StepKind.REQUEST_ENDED):
                terminal = st.on
                if kind == StepKind.REQUEST_ENDED and self.state in _END_STATES \
                        and current is not self.state:
                    marks.append((st.on, self.state, st.text))
                    current = self.state
                continue
            elif kind == StepKind.RETURN_REVERTED:
                terminal = None
                continue
            if new is not None and new is not current:
                marks.append((st.on, new, st.text))
                current = new

        out: list[Stage] = []
        for i, (start, state, text) in enumerate(marks):
            last = i == len(marks) - 1
            if not last:
                nxt = marks[i + 1][0]
                end = max(start, nxt - timedelta(days=1)) if nxt > start else start
            elif state in _END_STATES:
                end = start                      # one-day "cancelled" etc.
            else:
                end = max(start, terminal or self.end)
            current_span = last and self.is_open
            out.append(Stage(state, start, end,
                             self.description() if current_span else text, current_span))
        return out

    @property
    def wait_days(self) -> int | None:
        """Requested -> ready (or -> checked out if never seen as ready)."""
        r = self.request
        if not r or not r.placed_date:
            return None
        end = r.ready_on or (self.loan.checkout_date if self.loan else None)
        return (end - r.placed_date).days if end else None

    @property
    def shelf_days(self) -> int | None:
        """Ready -> checked out (days it waited on the hold shelf)."""
        r, loan = self.request, self.loan
        if not r or not r.ready_on or not loan or not loan.checkout_date:
            return None
        return (loan.checkout_date - r.ready_on).days

    @property
    def kept_days(self) -> int | None:
        loan = self.loan
        if not loan or not loan.checkout_date or not loan.returned_on:
            return None
        return (loan.returned_on - loan.checkout_date).days


def _waiting_text(r: Request, p: Projection | None) -> str:
    lines = []
    if r.status == HoldStatus.ACTIVE.value:
        if r.queue_position and r.queue_length:
            lines.append(f"Position {r.queue_position} of {r.queue_length}")
        c = r.copy_counts
        if c:
            lines.append(f"Copies: {c.get('available', 0)} on shelf, {c.get('checked_out', 0)} checked out")
        elif r.copies_owned is not None:
            lines.append(f"Copies: {r.copies_available or 0} on shelf of {r.copies_owned}")
    else:  # copy found / in transit: position no longer matters
        lines.append(_label(r.status_text, r.status))
    if p:
        lines.append(f"Estimated ready: {fmt_date(p.estimated_date)} "
                     f"({fmt_date(p.earliest)} – {fmt_date(p.latest)})")  # noqa: RUF001
    elif r.status == HoldStatus.INACTIVE.value:
        lines.append("Estimated ready: none while suspended")
    elif r.status == HoldStatus.ACTIVE.value:
        lines.append("Estimated ready: after a week of tracking")
    else:
        lines.append("Estimated ready: unknown")
    return "\n".join(lines)


def _journey(req: Request | None, loan: Loan | None, today: date,
             projection: Projection | None = None) -> Journey:
    base: Loan | Request
    if loan is not None:
        base = loan
    elif req is not None:
        base = req
    else:
        raise ValueError("journey needs a request or a loan")
    timeline = sorted([*(req.timeline if req else []), *(loan.timeline if loan else [])],
                      key=lambda s: s.on)
    if loan is not None:
        if loan.returned_on:
            state, end, is_open = JourneyState.RETURNED, loan.returned_on, False
        else:
            overdue = loan.due_date is not None and loan.due_date < today
            state = JourneyState.OVERDUE if overdue else JourneyState.CHECKED_OUT
            end, is_open = max(filter(None, [loan.due_date, today])), True
    else:
        assert req is not None  # guaranteed by the check above
        if req.ended_on:
            state = JourneyState(req.outcome) \
                if req.outcome and req.outcome in JourneyState._value2member_map_ \
                else JourneyState.REMOVED
            end, is_open = (timeline[-1].on if timeline else req.ended_on), False
        elif req.status == HoldStatus.READY.value:
            state, end, is_open = JourneyState.READY, max(filter(None, [req.pickup_by, today])), True
        else:
            end = projection.estimated_date if projection else today
            state = _STATE_FOR_STATUS.get(req.status, JourneyState.WAITING)
            is_open = True
    start = timeline[0].on if timeline else (base.first_seen or today)
    return Journey(
        id=(req.id if req else base.id),
        title=base.title,
        author=(loan.author if loan and loan.author else req.author if req else None),
        isbn=(loan.isbn if loan and loan.isbn else req.isbn if req else None),
        bib_id=base.bib_id,
        state=state,
        start=start,
        end=max(start, end),
        is_open=is_open,
        timeline=timeline,
        request=req,
        loan=loan,
        projection=projection,
        as_of=today,
    )


# --------------------------------------------------------------------------- #
# Tracker
# --------------------------------------------------------------------------- #

class Tracker:
    def __init__(self, *, due_soon_days: int | None = 2,
                 turnaround_days: int = DEFAULT_TURNAROUND_DAYS,
                 min_observation_days: int = MIN_OBSERVATION_DAYS,
                 default_loan_period_days: int = DEFAULT_LOAN_PERIOD_DAYS) -> None:
        self.loans: dict[str, Loan] = {}
        self.requests: dict[str, Request] = {}
        self.last_update: date | None = None
        # last check that read the checked-out page (full scope)
        self.last_loans_update: date | None = None
        self.due_soon_days = due_soon_days
        self.turnaround_days = turnaround_days
        self.min_observation_days = min_observation_days
        self.default_loan_period_days = default_loan_period_days
        self._seq = 0

    # -- persistence ------------------------------------------------------ #

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "last_update": _jsonable(self.last_update),
            "last_loans_update": _jsonable(self.last_loans_update),
            "seq": self._seq,
            "loans": {k: _jsonable(asdict(v)) for k, v in self.loans.items()},
            "requests": {k: _jsonable(asdict(v)) for k, v in self.requests.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, **kw: Any) -> Tracker:
        t = cls(**kw)
        if not data:
            return t
        t.last_update = _d(data.get("last_update"))
        # state saved before 0.10 only had full checks
        t.last_loans_update = _d(data.get("last_loans_update", data.get("last_update")))
        t._seq = data.get("seq", 0)
        t.loans = {k: _load(Loan, v) for k, v in data.get("loans", {}).items()}
        t.requests = {k: _load(Request, v) for k, v in data.get("requests", {}).items()}
        return t

    # -- what to fetch ---------------------------------------------------- #

    def missing_item_details(self, account: Account) -> list[Checkout]:
        """Checkouts whose Item Details haven't been fetched yet (fetch once)."""
        out = []
        for c in account.checkouts:
            loan = self._match_open_loan(c, set())
            if c.details_url and (loan is None or not loan.details_fetched):
                out.append(c)
        return out

    def _open_request(self, key: str) -> Request | None:
        return next((r for r in self.requests.values() if r.is_open and r.key == key), None)

    def missing_request_details(self, account: Account) -> list[Hold]:
        out = []
        for h in account.holds:
            req = self._open_request(request_key(h))
            if h.details_url and (req is None or not req.details_fetched):
                out.append(h)
        return out

    def requests_gone(self, holds: list[Hold]) -> list[Request]:
        """Open requests the Requests page no longer lists (picked up, cancelled,
        ...). Telling those apart needs the checked-out page too."""
        listed = {request_key(h) for h in holds}
        return [r for r in self.open_requests if r.key not in listed]

    @staticmethod
    def bib_ids(account: Account) -> list[str]:
        ids = [c.bib_id for c in account.checkouts] + [h.bib_id for h in account.holds]
        return list(dict.fromkeys(i for i in ids if i))

    @property
    def open_loans(self) -> list[Loan]:
        return [x for x in self.loans.values() if x.is_open]

    @property
    def open_requests(self) -> list[Request]:
        return [x for x in self.requests.values() if x.is_open]

    def typical_loan_period_days(self) -> int:
        """Internal seed for the estimate: median loan length from your checkouts.

        Other borrowers' due dates aren't shown by the catalog, so the estimate
        assumes their copies come back within about this long. Falls back to
        ``default_loan_period_days`` until one of your loans has been measured.
        """
        periods = sorted(x.loan_period_days for x in self.loans.values() if x.loan_period_days)
        return periods[len(periods) // 2] if periods else self.default_loan_period_days

    def project(self, req: Request, today: date) -> Projection | None:
        """Estimated ready date for an open request (recomputed every call)."""
        return project_availability(req, today, loan_period_days=self.typical_loan_period_days(),
                                    turnaround_days=self.turnaround_days,
                                    min_observation_days=self.min_observation_days)

    def journeys(self, today: date) -> list[Journey]:
        """One record per book lifecycle (linked request + loan), newest first."""
        out = []
        for loan in self.loans.values():
            out.append(_journey(self.requests.get(loan.request_id or ""), loan, today))
        for req in self.requests.values():
            if not req.loan_id:
                proj = self.project(req, today) if req.is_open else None
                out.append(_journey(req, None, today, proj))
        return sorted(out, key=lambda j: j.start, reverse=True)

    def checked_out(self, today: date) -> list[Journey]:
        """Books you have now, soonest due first (overdue books come first)."""
        js = [j for j in self.journeys(today) if j.loan and j.is_open]
        return sorted(js, key=lambda j: (j.key_date or date.max, j.title.lower()))

    def requested(self, today: date) -> list[Journey]:
        """Requests the catalog still lists: ready first, then in transit, copy
        found, waiting, suspended, and last any ended-but-still-listed ones
        (cancelled requests stay listed ~14 days). Within a group by date
        (pick-up-by or estimate; no estimate last)."""
        order = {JourneyState.READY: 0, JourneyState.IN_TRANSIT: 1, JourneyState.COPY_FOUND: 2,
                 JourneyState.WAITING: 3, JourneyState.SUSPENDED: 4}
        js = [j for j in self.journeys(today) if j.request and j.is_open and not j.loan]
        return sorted(js, key=lambda j: (order.get(j.state, 9), j.key_date or date.max,
                                         j.title.lower()))

    def recently_finished(self, today: date, days: int = 30) -> list[Journey]:
        """Journeys that ended within the last ``days`` (returned, cancelled, ...)."""
        since = today - timedelta(days=days)
        js = [j for j in self.journeys(today) if not j.is_open and j.end >= since]
        return sorted(js, key=lambda j: j.end, reverse=True)

    def prune(self, before: date) -> int:
        """Drop finished journeys that ended before ``before``. Returns records removed.

        A request linked to a loan is kept as long as the loan is, so a book's
        journey is never split.
        """
        old_l = [k for k, v in self.loans.items() if v.returned_on and v.returned_on < before]
        old_r = [k for k, v in self.requests.items() if v.ended_on and v.ended_on < before
                 and (not v.loan_id or v.loan_id in old_l)]
        for k in old_l:
            del self.loans[k]
        for k in old_r:
            del self.requests[k]
        return len(old_l) + len(old_r)

    # -- main entry ------------------------------------------------------- #

    def update(
        self,
        account: Account,
        today: date,
        *,
        item_details: dict[str, ItemDetails | None] | None = None,
        request_details: dict[str, RequestDetails | None] | None = None,
        titles: dict[str, TitleInfo] | None = None,
        include_loans: bool = True,
    ) -> list[Event]:
        """Apply one successful check. Returns events in a stable order.

        With ``include_loans=False`` (a requests-only check) ``account.checkouts``
        is ignored and loans are left untouched. Requests that are no longer
        listed must not be applied that way: a request that disappeared may have
        become a loan, which only the checked-out page shows, so this raises
        ``ValueError`` -- ``run_check`` fetches the checked-out page instead.
        """
        item_details = item_details or {}
        request_details = request_details or {}
        titles = titles or {}
        events: list[Event] = []

        if include_loans:
            loan_matches = self._update_loans(account, today, item_details, titles, events)
        else:
            if gone := self.requests_gone(account.holds):
                raise ValueError(f"{len(gone)} request(s) no longer listed; "
                                 "a requests-only update can't tell if they were picked up")
            loan_matches = {}
        self._update_requests(account, today, request_details, titles, loan_matches, events)

        self.last_update = today
        if include_loans:
            self.last_loans_update = today
        return events

    # -- loans ------------------------------------------------------------ #

    def _match_open_loan(self, c: Checkout, taken: set[str]) -> Loan | None:
        open_loans = [x for x in self.loans.values() if x.is_open and x.id not in taken]
        for attr in ("details_url", "bib_id"):
            v = getattr(c, attr)
            if v:
                for loan in open_loans:
                    if getattr(loan, attr) == v:
                        return loan
        for loan in open_loans:
            if loan.title.lower() == c.title.lower():
                return loan
        return None

    def _reverted_loan(self, c: Checkout, d: ItemDetails | None) -> Loan | None:
        """A loan we closed at the last check that the library lists again."""
        for loan in self.loans.values():
            if loan.is_open or loan.returned_on != self.last_loans_update:
                continue
            same_copy = (c.details_url and c.details_url == loan.details_url) or (
                c.bib_id and c.bib_id == loan.bib_id)
            same_checkout = d is None or d.checkout_date is None or d.checkout_date == loan.checkout_date
            if same_copy and same_checkout:
                return loan
        return None

    def _new_id(self, prefix: str, ref: str | None) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}" + (f"-{ref}" if ref else "")

    def _update_loans(
        self,
        account: Account,
        today: date,
        item_details: dict[str, ItemDetails | None],
        titles: dict[str, TitleInfo],
        events: list[Event],
    ) -> dict[str, Loan]:
        seen: set[str] = set()
        new_by_bib: dict[str, Loan] = {}
        for c in account.checkouts:
            d = item_details.get(item_key(c))
            loan = self._match_open_loan(c, seen)
            if loan is None and (loan := self._reverted_loan(c, d)) is not None:
                loan.returned_on = None
                _add_step(loan, today, StepKind.RETURN_REVERTED, "Listed as checked out again by the library")
                events.append(Event(EventType.RETURN_REVERTED, today, loan.id, loan.title))
            if loan is None:
                loan = Loan(id=self._new_id("loan", c.bib_id), title=c.title, first_seen=today)
                self.loans[loan.id] = loan
                self._apply_checkout(loan, c, today, initial=True)
                self._apply_item_details(loan, d)
                self._apply_title(loan, titles.get(c.bib_id or ""))
                _add_step(loan, loan.checkout_date or today, StepKind.CHECKED_OUT, _checkout_text(loan))
                events.append(Event(EventType.CHECKED_OUT, today, loan.id, loan.title, {
                    "checkout_date": _jsonable(loan.checkout_date), "due_date": _jsonable(loan.due_date)}))
                if loan.bib_id:
                    new_by_bib[loan.bib_id] = loan
            else:
                self._apply_item_details(loan, d)
                self._apply_title(loan, titles.get(c.bib_id or ""))
                self._apply_checkout(loan, c, today, initial=False, events=events)
            seen.add(loan.id)
            self._due_events(loan, c, today, events)

        for loan in self.loans.values():
            if loan.is_open and loan.id not in seen:
                loan.returned_on = today
                kept = (today - loan.checkout_date).days if loan.checkout_date else None
                between = f" (between {fmt_date(loan.last_seen)} and {fmt_date(today)})" \
                    if loan.last_seen and loan.last_seen != today else ""
                _add_step(loan, today, StepKind.RETURNED,
                          f"Returned{between}" + (f", kept {kept} days" if kept is not None else ""))
                events.append(Event(EventType.RETURNED, today, loan.id, loan.title, {
                    "returned_after": _jsonable(loan.last_seen),
                    "days_overdue": loan.max_days_overdue}))
        return new_by_bib

    def _apply_checkout(self, loan: Loan, c: Checkout, today: date, *, initial: bool,
                        events: list[Event] | None = None) -> None:
        for attr in ("bib_id", "details_url", "call_number", "owning_library", "format", "isbn"):
            v = getattr(c, attr)
            if v and not getattr(loan, attr):
                setattr(loan, attr, v)
        if c.author and not loan.author:
            loan.author = c.author
        loan.last_seen = today
        if initial:
            loan.due_date, loan.renewals_left = c.due_date, c.renewals_left
            loan.can_renew = c.can_renew
            return
        if c.due_date != loan.due_date:
            kind = "renewed" if (loan.due_date and c.due_date and c.due_date > loan.due_date) \
                else "due_date_changed"
            if kind == "renewed":
                loan.renewals_used += 1
            _add_step(loan, today, StepKind.RENEWED if kind == "renewed" else StepKind.DUE_CHANGED,
                      f"{'Renewed' if kind == 'renewed' else 'Due date changed'}: "
                      f"due {fmt_date(loan.due_date)} → {fmt_date(c.due_date)}")
            assert events is not None  # passed for every non-initial update
            events.append(Event(EventType(kind), today, loan.id, loan.title, {
                "old_due_date": _jsonable(loan.due_date), "due_date": _jsonable(c.due_date),
                "renewals_left": c.renewals_left}))
            loan.due_date = c.due_date
        loan.renewals_left = c.renewals_left
        loan.can_renew = c.can_renew

    def _due_events(self, loan: Loan, c: Checkout, today: date, events: list[Event]) -> None:
        days = c.days_until_due(today)
        if days is None or c.due_date is None:
            return
        was_overdue = loan.max_days_overdue > 0
        if days < 0:
            loan.max_days_overdue = max(loan.max_days_overdue, -days)
            if not was_overdue:
                _add_step(loan, c.due_date + timedelta(days=1), StepKind.OVERDUE,
                          f"Overdue (was due {fmt_date(c.due_date)})")
                events.append(Event(EventType.BECAME_OVERDUE, today, loan.id, loan.title,
                                    {"due_date": _jsonable(c.due_date), "days_overdue": -days}))
        elif self.due_soon_days is not None and days == self.due_soon_days:
            events.append(Event(EventType.DUE_SOON, today, loan.id, loan.title, {
                "due_date": _jsonable(c.due_date), "days_left": days, "can_renew": c.can_renew}))

    @staticmethod
    def _apply_item_details(loan: Loan, d: ItemDetails | None) -> None:
        if d is None:
            return
        loan.details_fetched = True
        loan.checkout_date = d.checkout_date or loan.checkout_date
        loan.loaning_branch = d.loaning_branch or loan.loaning_branch
        loan.owning_library = d.owning_library or loan.owning_library
        loan.item_barcode = d.item_barcode or loan.item_barcode
        loan.call_number = loan.call_number or d.call_number
        loan.author = loan.author or d.author
        loan.format = loan.format or d.format
        if (st := _step(loan, StepKind.CHECKED_OUT)) is not None:
            st.on = loan.checkout_date or st.on
            st.text = _checkout_text(loan)
        if loan.loan_period_days is None and loan.checkout_date and loan.renewals_used == 0 \
                and loan.due_date and loan.due_date > loan.checkout_date:
            loan.loan_period_days = (loan.due_date - loan.checkout_date).days

    @staticmethod
    def _apply_title(rec: Loan | Request, t: TitleInfo | None) -> None:
        """Author/ISBN/format recorded once; copy/request counts refreshed every check."""
        if t is None:
            return
        rec.author = rec.author or t.author
        rec.isbn = rec.isbn or t.isbn
        rec.format = rec.format or t.format
        rec.copies_owned = t.copies_owned if t.copies_owned is not None else rec.copies_owned
        rec.copies_available = t.copies_available if t.copies_available is not None else rec.copies_available
        rec.current_requests = t.current_requests if t.current_requests is not None else rec.current_requests
        if isinstance(rec, Request):
            if t.copies is not None:
                rec.copy_counts = t.copies.as_dict()
            elif rec.status != HoldStatus.ACTIVE.value:
                rec.copy_counts = None   # only kept while waiting in line

    # -- requests --------------------------------------------------------- #

    def _update_requests(
        self,
        account: Account,
        today: date,
        request_details: dict[str, RequestDetails | None],
        titles: dict[str, TitleInfo],
        new_loans_by_bib: dict[str, Loan],
        events: list[Event],
    ) -> None:
        seen: set[str] = set()
        for h in account.holds:
            key = request_key(h)
            req = self._open_request(key)
            d = request_details.get(key)
            if req is None:
                req = Request(id=self._new_id("req", h.hold_id or h.bib_id), key=key, title=h.title,
                              bib_id=h.bib_id, hold_id=h.hold_id, first_seen=today)
                self.requests[req.id] = req
                self._apply_hold(req, h, today)
                self._apply_request_details(req, d)
                self._apply_title(req, titles.get(h.bib_id or ""))
                _add_step(req, req.placed_date or h.status_date or today, StepKind.REQUESTED,
                          _requested_text(req))
                if h.status is HoldStatus.READY:
                    req.ready_on = h.status_date or today
                    _add_step(req, req.ready_on, StepKind.READY, _ready_text(req))
                elif h.status not in (HoldStatus.ACTIVE, HoldStatus.UNKNOWN):
                    _add_step(req, h.status_date or today, StepKind.STATUS,
                              _label(h.status_text, req.status), req.status)
                events.append(Event(EventType.REQUEST_PLACED, today, req.id, req.title, {
                    "placed_date": _jsonable(req.placed_date), "status": req.status}))
                if h.status is HoldStatus.READY:
                    events.append(self._ready_event(req, today))
            else:
                old = req.status
                self._apply_hold(req, h, today)
                self._apply_request_details(req, d)
                self._apply_title(req, titles.get(h.bib_id or ""))
                if req.status != old:
                    if h.status is HoldStatus.READY:
                        req.ready_on = h.status_date or today
                        _add_step(req, req.ready_on, StepKind.READY, _ready_text(req))
                    else:
                        _add_step(req, h.status_date or today, StepKind.STATUS,
                                  _label(h.status_text, req.status), req.status)
                    events.append(Event(EventType.REQUEST_STATUS_CHANGED, today, req.id, req.title, {
                        "old_status": old, "status": req.status, "status_text": req.status_text}))
                    if h.status is HoldStatus.READY:
                        events.append(self._ready_event(req, today))
            seen.add(req.id)

        for req in self.requests.values():
            if not req.is_open or req.id in seen:
                continue
            req.ended_on = today
            loan = new_loans_by_bib.get(req.bib_id or "")
            if loan is not None and loan.request_id is None:
                req.outcome, req.loan_id, loan.request_id = RequestOutcome.FULFILLED.value, loan.id, req.id
                events.append(Event(EventType.REQUEST_FULFILLED, today, req.id, req.title, {
                    "loan_id": loan.id, "placed_date": _jsonable(req.placed_date),
                    "checkout_date": _jsonable(loan.checkout_date)}))
            else:
                req.outcome = _ENDED_BY_STATUS.get(HoldStatus(req.status), RequestOutcome.REMOVED).value
                ended_on = req.status_date if req.outcome != "removed" and req.status_date else today
                _add_step(req, ended_on, StepKind.REQUEST_ENDED, {
                    "cancelled": "Request cancelled", "expired": "Request expired (no copy in time)",
                    "unclaimed": "Not picked up (unclaimed)", "not_supplied": "Not supplied (no copy found)",
                }.get(req.outcome, "Request removed by the library"))
                events.append(Event(EventType(f"request_{req.outcome}"), today, req.id, req.title, {
                    "last_status": req.status, "status_date": _jsonable(req.status_date)}))

    @staticmethod
    def _ready_event(req: Request, today: date) -> Event:
        return Event(EventType.REQUEST_READY, today, req.id, req.title, {
            "pickup_location": req.pickup_location, "pickup_by": _jsonable(req.pickup_by)})

    @staticmethod
    def _apply_hold(req: Request, h: Hold, today: date) -> None:
        req.last_seen = today
        req.status, req.status_text = h.status.value, h.status_text
        req.status_date = h.status_date or req.status_date
        req.queue_position, req.queue_length = h.queue_position, h.queue_length
        if h.queue_position is not None:
            if req.first_position is None:
                req.first_position, req.first_position_on = h.queue_position, today
            if h.queue_position != req.last_position:
                req.last_position, req.last_position_change_on = h.queue_position, today
        req.pickup_by = h.pickup_by
        req.pickup_location = h.pickup_location or req.pickup_location
        req.details_url = h.details_url or req.details_url
        req.placed_date = req.placed_date or h.requested_date
        req.expiration_date = h.expires or req.expiration_date
        req.isbn = req.isbn or h.isbn
        req.author = req.author or h.author
        req.format = req.format or h.format

    @staticmethod
    def _apply_request_details(req: Request, d: RequestDetails | None) -> None:
        if d is None:
            return
        req.details_fetched = True
        req.placed_date = d.placed_date or req.placed_date
        req.activation_date = d.activation_date or req.activation_date
        req.expiration_date = d.expiration_date or req.expiration_date
        req.author = req.author or d.author
        req.isbn = req.isbn or d.isbn
        req.format = req.format or d.format
        if (st := _step(req, StepKind.REQUESTED)) is not None and req.placed_date:
            st.on = req.placed_date

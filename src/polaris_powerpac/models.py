"""Data models returned by the client."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum


class HoldStatus(StrEnum):
    ACTIVE = "active"          # waiting in queue
    PENDING = "pending"        # being located / pulled
    IN_TRANSIT = "in_transit"
    READY = "ready"            # held / ready for pickup
    INACTIVE = "inactive"      # suspended / paused
    UNCLAIMED = "unclaimed"
    NOT_SUPPLIED = "not_supplied"  # no copy could be found
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class Checkout:
    title: str
    due_date: date | None
    author: str | None = None
    format: str | None = None
    renewals_left: int | None = None
    can_renew: bool | None = None      # None = catalog doesn't indicate
    call_number: str | None = None
    owning_library: str | None = None
    bib_id: str | None = None          # Polaris title record number ("cn")
    isbn: str | None = None
    upc: str | None = None
    details_url: str | None = None     # per-item "Item Details" page (relative to catalog)
    item_id: str | None = None
    cover_url: str | None = None
    raw: dict[str, str] = field(default_factory=dict, repr=False)

    def days_until_due(self, today: date | None = None) -> int | None:
        if self.due_date is None:
            return None
        return (self.due_date - (today or date.today())).days

    def is_overdue(self, today: date | None = None) -> bool:
        days = self.days_until_due(today)
        return days is not None and days < 0

    def days_overdue(self, today: date | None = None) -> int:
        """Days past the due date; 0 if not overdue or no due date."""
        days = self.days_until_due(today)
        return -days if days is not None and days < 0 else 0


@dataclass(slots=True)
class Hold:
    title: str
    status: HoldStatus
    status_text: str
    author: str | None = None
    format: str | None = None
    pickup_location: str | None = None
    queue_position: int | None = None
    queue_length: int | None = None
    pickup_by: date | None = None      # "held until" date when ready
    expires: date | None = None        # request expiration date
    requested_date: date | None = None  # when the request was placed, if shown
    status_date: date | None = None     # "(as of 12/11/2026)": when status last changed
    details_url: str | None = None      # per-request information page
    hold_id: str | None = None
    bib_id: str | None = None
    isbn: str | None = None
    upc: str | None = None
    cover_url: str | None = None
    raw: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def is_ready(self) -> bool:
        return self.status is HoldStatus.READY


@dataclass(slots=True)
class ItemDetails:
    """Per-checkout "Item Details" page (logged-in)."""

    title: str | None = None
    author: str | None = None
    publisher: str | None = None
    format: str | None = None
    item_barcode: str | None = None
    call_number: str | None = None
    owning_library: str | None = None
    loaning_branch: str | None = None
    checkout_date: date | None = None
    due_date: date | None = None
    requested_date: date | None = None
    renewals_permitted: int | None = None
    renewal_blocked_reasons: list[str] = field(default_factory=list)
    raw: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(slots=True)
class RequestDetails:
    """Per-request information page (logged-in)."""

    title: str | None = None
    author: str | None = None
    isbns: list[str] = field(default_factory=list)
    format: str | None = None
    series: str | None = None
    status: HoldStatus = HoldStatus.UNKNOWN
    status_text: str | None = None
    status_date: date | None = None
    placed_date: date | None = None       # "Date Placed": when you requested it
    activation_date: date | None = None   # can be later if placed as "start later"
    expiration_date: date | None = None
    pickup_location: str | None = None
    process: str | None = None            # e.g. "First available copy."
    raw: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def isbn(self) -> str | None:
        return self.isbns[0] if self.isbns else None


class CopyStatus(StrEnum):
    """Normalised status of one physical copy (from the availability list)."""

    AVAILABLE = "available"        # "In"
    CHECKED_OUT = "checked_out"    # "Out"
    HELD = "held"                  # on a hold shelf for someone
    IN_TRANSIT = "in_transit"      # "Transferred", "In-Transit"
    ON_ORDER = "on_order"          # not arrived yet
    IN_PROCESSING = "in_processing"
    MISSING = "missing"            # lost, missing, claimed returned, withdrawn
    OTHER = "other"


@dataclass(slots=True)
class CopyCounts:
    """How a title's copies break down right now. All ints (HA friendly)."""

    total: int = 0
    available: int = 0
    checked_out: int = 0
    held: int = 0
    in_transit: int = 0
    on_order: int = 0
    in_processing: int = 0
    missing: int = 0
    other: int = 0
    labels: dict[str, int] = field(default_factory=dict)   # the catalog's own labels

    @property
    def circulating(self) -> int:
        """Copies that exist and can be lent (excludes on order, processing, missing)."""
        return self.total - self.on_order - self.in_processing - self.missing

    def as_dict(self) -> dict[str, int]:
        """Normalised counts, e.g. for a response or calendar text."""
        return {"total": self.total} | {s.value: getattr(self, s.value) for s in CopyStatus}

    def summary(self) -> str:
        return describe_copies(self.as_dict())


def describe_copies(counts: dict[str, int]) -> str:
    """"87 copies: 63 checked out, 11 held, 7 in transit, 6 on order"."""
    parts = [f"{counts[s.value]} {s.value.replace('_', ' ')}" for s in CopyStatus
             if counts.get(s.value)]
    total = counts.get("total", 0)
    return f"{total} {'copy' if total == 1 else 'copies'}" + (f": {', '.join(parts)}" if parts else "")


@dataclass(slots=True)
class BranchAvailability:
    name: str
    available: int
    total: int


@dataclass(slots=True)
class TitleInfo:
    """Public catalog record for a title (no login needed)."""

    bib_id: str
    title: str | None = None
    author: str | None = None
    isbns: list[str] = field(default_factory=list)
    format: str | None = None
    year: str | None = None
    series: str | None = None
    copies_owned: int | None = None
    copies_available: int | None = None
    current_requests: int | None = None
    branches: list[BranchAvailability] | None = None  # None = not fetched
    copies: CopyCounts | None = None                  # per-copy status counts; None = not fetched
    result_pos: str | None = None                     # position in search results (internal)
    raw: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def isbn(self) -> str | None:
        return self.isbns[0] if self.isbns else None

    @property
    def copies_listed(self) -> int | None:
        return sum(b.total for b in self.branches) if self.branches is not None else None


@dataclass(slots=True)
class Account:
    checkouts: list[Checkout]
    holds: list[Hold]

    @property
    def overdue(self) -> list[Checkout]:
        return [c for c in self.checkouts if c.is_overdue()]

    @property
    def ready_for_pickup(self) -> list[Hold]:
        return [h for h in self.holds if h.is_ready]

    @property
    def next_due(self) -> Checkout | None:
        dated = [(c.due_date, i, c) for i, c in enumerate(self.checkouts) if c.due_date]
        return min(dated)[2] if dated else None

"""One complete check: the call a Home Assistant coordinator makes.

Order and failure policy live here so integrations don't reimplement them:

1. Account pages (checkouts + requests). Any failure aborts the whole check
   and the tracker is left untouched -- a page that didn't load says nothing
   about the library's state.
2. Details pages, only for loans/requests not seen before, capped per check
   to spread load. A failed details page is skipped and retried next check.
3. One batched title search for author/ISBN and copy/request counts. If it
   fails, the check still completes with the previous counts.
4. ``tracker.update`` applies everything and returns events.

Scopes (``scope=``):

* ``CheckScope.FULL`` -- everything above (e.g. once a day).
* ``CheckScope.REQUESTS`` -- a lighter check for "ready for pickup" between full
  checks: the Requests page only, new requests' details, no title search, loans
  untouched. If a request the tracker knows has disappeared (picked up,
  cancelled, ...), the checked-out page is fetched too so a pickup is recorded
  as a loan linked to its request; ``CheckResult.scope`` is then ``FULL``
  (still without the title search).

Auth failures always propagate (``PolarisAuthError``) so the caller can stop
polling and ask for new credentials instead of risking a lockout.
"""

from __future__ import annotations

import logging
from enum import StrEnum
from dataclasses import dataclass, field
from datetime import date

from .client import PolarisClient
from .exceptions import PolarisAuthError, PolarisError
from .models import Account, HoldStatus, ItemDetails, RequestDetails, TitleInfo
from .tracker import Event, Tracker, item_key, request_key

_LOGGER = logging.getLogger(__name__)

DEFAULT_MAX_DETAILS_PER_CHECK = 20


class CheckScope(StrEnum):
    FULL = "full"            # checked out + requests (+ title search)
    REQUESTS = "requests"    # requests page only; loans untouched


@dataclass
class CheckResult:
    account: Account
    events: list[Event]
    titles: dict[str, TitleInfo]
    details_fetched: int = 0
    details_pending: int = 0            # left for the next check (cap or failure)
    warnings: list[str] = field(default_factory=list)
    scope: CheckScope = CheckScope.FULL  # what was actually applied


async def run_check(
    client: PolarisClient,
    tracker: Tracker,
    today: date,
    *,
    scope: CheckScope | str = CheckScope.FULL,
    fetch_titles: bool | None = None,
    max_details_per_check: int = DEFAULT_MAX_DETAILS_PER_CHECK,
) -> CheckResult:
    """Fetch, enrich and apply one check. See module docstring for the policy.

    ``fetch_titles`` defaults to True for a full check, False for a requests check.
    In a requests check that isn't escalated, ``result.account.checkouts`` is empty
    (not fetched) -- read loans from the tracker.

    Raises ``PolarisAuthError`` (stop polling, re-authenticate) or another
    ``PolarisError`` if the account pages couldn't be read (retry later).
    """
    scope = CheckScope(scope)
    if fetch_titles is None:
        fetch_titles = scope is CheckScope.FULL
    if scope is CheckScope.FULL:
        account = await client.get_account()
    else:
        holds = await client.get_holds()
        if tracker.requests_gone(holds):
            # Picked up or ended? Only the checked-out page can tell.
            scope = CheckScope.FULL
            account = Account(checkouts=await client.get_checkouts(), holds=holds)
        else:
            account = Account(checkouts=[], holds=holds)
    warnings: list[str] = []

    todo_items = tracker.missing_item_details(account)
    todo_reqs = tracker.missing_request_details(account)
    budget = max(max_details_per_check, 0)
    item_details: dict[str, ItemDetails | None] = {}
    request_details: dict[str, RequestDetails | None] = {}
    fetched = 0

    for c in todo_items[:budget]:
        try:
            item_details[item_key(c)] = await client.get_item_details(c)
            fetched += 1
        except PolarisAuthError:
            raise
        except PolarisError as err:
            warnings.append(f"Item details for {c.title!r}: {err}")
    budget -= len(todo_items[:budget])
    for h in todo_reqs[:budget]:
        try:
            request_details[request_key(h)] = await client.get_request_details(h)
            fetched += 1
        except PolarisAuthError:
            raise
        except PolarisError as err:
            warnings.append(f"Request details for {h.title!r}: {err}")
    pending = len(todo_items) + len(todo_reqs) - fetched

    titles: dict[str, TitleInfo] = {}
    if fetch_titles and (ids := tracker.bib_ids(account)):
        # per-copy breakdown only for holds still waiting in line (+1 request each)
        waiting = [h.bib_id for h in account.holds if h.status is HoldStatus.ACTIVE and h.bib_id]
        try:
            titles = await client.get_titles(ids, copy_details_for=waiting)
        except PolarisAuthError:
            raise
        except PolarisError as err:
            warnings.append(f"Title search: {err}")

    for w in warnings:
        _LOGGER.warning("%s", w)

    events = tracker.update(account, today, item_details=item_details,
                            request_details=request_details, titles=titles,
                            include_loans=scope is CheckScope.FULL)
    return CheckResult(account=account, events=events, titles=titles,
                       details_fetched=fetched, details_pending=pending, warnings=warnings,
                       scope=scope)

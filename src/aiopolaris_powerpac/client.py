"""Async client for Polaris PowerPAC patron accounts."""

from __future__ import annotations

import asyncio
import logging
import time
from importlib.metadata import PackageNotFoundError, version
from collections.abc import Callable, Iterable
from types import TracebackType
from typing import Any, TypeVar

import aiohttp
from yarl import URL

from . import parsers
from .exceptions import PolarisAuthError, PolarisConnectionError, PolarisNotCatalogError
from .models import Account, Checkout, Hold, HoldStatus, ItemDetails, RequestDetails, TitleInfo

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")


_USER_FIELD = "ctl00$BodyMainContent$textboxBarcodeUsername"
_PASS_FIELD = "ctl00$BodyMainContent$textboxPassword"
_SUBMIT_FIELD = "ctl00$BodyMainContent$buttonSubmit"

def _library_version() -> str:
    try:
        return version("aiopolaris-powerpac")
    except PackageNotFoundError:  # running from a source tree
        return "dev"


# Identify honestly: a personal account tool, not a browser.
_HEADERS = {
    "User-Agent": f"aiopolaris-powerpac/{_library_version()} (personal library account sync; Home Assistant)",
    "Accept": "text/html,application/xhtml+xml",
}

# Minimum gap between requests to the catalog. A daily check is ~5 requests,
# so this costs a few seconds and keeps load on the library's server gentle.
DEFAULT_REQUEST_INTERVAL = 1.0


def normalize_catalog_url(url: str) -> tuple[URL, str | None]:
    """Turn any PowerPAC page URL into ``(base_url, ctx)``.

    Accepts e.g. ``https://catalog.example.org/polaris/default.aspx?ctx=3.1033.0.0.1``,
    ``https://catalog.example.org/polaris/patronaccount/itemsout.aspx`` or just
    ``catalog.example.org/polaris``. ``ctx`` (org.language.x.x.x) is returned
    if present in the URL, else None (the catalog then uses its default org).
    """
    url = url.strip()
    if not url or any(c.isspace() for c in url):
        raise ValueError(f"Invalid catalog URL: {url!r}")
    if "://" not in url:
        if url.lower().startswith(("http:", "https:")):
            raise ValueError(f"Invalid catalog URL (malformed scheme): {url!r}")
        url = "https://" + url
    try:
        parsed = URL(url)
    except ValueError as err:
        raise ValueError(f"Invalid catalog URL: {url!r}") from err
    host = parsed.host or ""
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError(f"Invalid catalog URL: {url!r}")
    if "." not in host and host != "localhost" and ":" not in host:
        raise ValueError(
            f"Invalid catalog URL {url!r}: host {host!r} has no domain ending (.org, .com, ...)"
        )
    ctx = parsed.query.get("ctx")
    parts = [p for p in parsed.path.split("/") if p]
    lower = [p.lower() for p in parts]
    if "polaris" in lower:
        parts = parts[: lower.index("polaris") + 1]
    else:
        while parts and (parts[-1].lower().endswith(".aspx") or parts[-1].lower() == "patronaccount"):
            parts.pop()
    base = parsed.with_path("/" + "/".join(parts) + "/" if parts else "/").with_query(None).with_fragment(None)
    return base, ctx


class PolarisClient:
    """Scrapes a Polaris PowerPAC catalog for a single patron.

    ``catalog_url`` is any URL from the library's PowerPAC catalog (see
    :func:`normalize_catalog_url`). ``ctx`` overrides the one in the URL.
    ``status_overrides`` maps this catalog's hold-status labels to
    :class:`HoldStatus` where they differ from Polaris defaults, e.g.
    ``{"Active": "pending"}``.

    Pass an existing ``aiohttp.ClientSession`` (e.g. Home Assistant's
    ``async_create_clientsession``) or let the client manage its own.
    The session must have its own cookie jar - don't share HA's global one.
    """

    def __init__(
        self,
        catalog_url: str,
        barcode: str,
        pin: str,
        *,
        ctx: str | None = None,
        status_overrides: dict[str, HoldStatus | str] | None = None,
        session: aiohttp.ClientSession | None = None,
        timeout: float = 30,
        parse_in_thread: bool = True,
        request_interval: float | None = None,
    ) -> None:
        self._barcode = barcode
        self._pin = pin
        self._base, url_ctx = normalize_catalog_url(catalog_url)
        raw = catalog_url.strip()
        self._input_url = URL(raw if "://" in raw else "https://" + raw).with_fragment(None)
        self._ctx_override = ctx
        self._status_overrides = (
            {k: HoldStatus(v) for k, v in status_overrides.items()} if status_overrides else None
        )
        self._ctx = ctx or url_ctx
        self._catalog_verified = False
        self._session = session
        self._owns_session = session is None
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._logged_in = False
        self._lock = asyncio.Lock()
        # HTML parsing takes ~15-80 ms per page; keep it off the event loop
        # (Home Assistant) by default.
        self._parse_in_thread = parse_in_thread
        self._request_interval = (
            DEFAULT_REQUEST_INTERVAL if request_interval is None else request_interval
        )
        self._last_request = 0.0

    # -- lifecycle --------------------------------------------------------- #

    async def __aenter__(self) -> PolarisClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True), headers=_HEADERS
            )
            self._owns_session = True
        return self._session

    @property
    def base_url(self) -> str:
        return str(self._base)

    @property
    def ctx(self) -> str | None:
        return self._ctx

    def _url(self, path: str) -> URL:
        url = self._base.join(URL(path))
        return url.update_query(ctx=self._ctx) if self._ctx else url

    async def _parse(self, fn: Callable[..., _T], *args: Any) -> _T:
        if self._parse_in_thread:
            return await asyncio.to_thread(fn, *args)
        return fn(*args)

    # -- HTTP -------------------------------------------------------------- #

    async def _request(self, method: str, url: URL, **kw: Any) -> tuple[URL, str]:
        session = self._get_session()
        wait = self._last_request + self._request_interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = time.monotonic()
        try:
            async with session.request(
                method, url, timeout=self._timeout, headers=_HEADERS, **kw
            ) as resp:
                if resp.status >= 400:
                    raise PolarisConnectionError(f"HTTP {resp.status} for {url}", resp.status)
                return resp.url, await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise PolarisConnectionError(f"Error talking to {url}: {err}") from err

    # -- auth -------------------------------------------------------------- #

    async def login(self) -> None:
        """Log in. Raises PolarisAuthError on bad credentials."""
        async with self._lock:
            await self._login()

    async def _try_logon_page(self) -> str | None:
        try:
            _, html = await self._request("GET", self._url("logon.aspx"))
        except PolarisConnectionError as err:
            if err.status is None:  # DNS / connect / timeout: not worth probing further
                raise
            return None
        return html if parsers.is_login_page(html) else None

    async def _get_logon_page(self) -> str:
        """GET logon.aspx; if the URL isn't a catalog, look for a catalog link.

        Credentials are only ever POSTed to a page that has the PowerPAC
        login form, never to whatever URL the user typed.
        """
        html = await self._try_logon_page()
        if html is not None:
            self._catalog_verified = True
            return html
        if self._catalog_verified:
            raise PolarisConnectionError(f"Login page missing at {self._url('logon.aspx')}")

        _, page = await self._request("GET", self._input_url)
        link = parsers.find_catalog_link(page, str(self._input_url))
        if link:
            base, ctx = normalize_catalog_url(link)
            _LOGGER.debug("Found catalog link %s on %s", base, self._input_url)
            self._base, self._ctx = base, self._ctx_override or ctx
            html = await self._try_logon_page()
            if html is not None:
                self._catalog_verified = True
                return html
        raise PolarisNotCatalogError(
            f"{self._input_url} is not a Polaris PowerPAC catalog and no catalog link "
            "was found on it. Use the URL of your library's online catalog "
            "(it usually contains '/polaris/')."
        )

    async def logout(self) -> None:
        """End the catalog session (frees it on the library's server). Optional."""
        async with self._lock:
            if not self._logged_in:
                return
            self._logged_in = False
            try:
                await self._request("GET", self._url("logon.aspx").update_query(logoff="1"))
            except PolarisConnectionError as err:
                _LOGGER.debug("Logout failed (ignored): %s", err)

    async def verify_catalog(self) -> str:
        """Check the URL (following a homepage link if needed) without logging in.

        Returns the resolved catalog base URL. Useful for config-flow validation.
        """
        async with self._lock:
            await self._get_logon_page()
            return self.base_url

    async def _login(self) -> None:
        html = await self._get_logon_page()
        url = self._url("logon.aspx")  # base may have changed during discovery
        form = await self._parse(parsers.hidden_form_fields, html)
        form.update(
            {_USER_FIELD: self._barcode, _PASS_FIELD: self._pin, _SUBMIT_FIELD: "Login"}
        )
        final_url, html = await self._request("POST", url, data=form)
        if "logon.aspx" in final_url.path.lower() or parsers.is_login_page(html):
            self._logged_in = False
            msg = parsers.login_error_message(html) or "Login failed"
            raise PolarisAuthError(msg)
        self._logged_in = True
        _LOGGER.debug("Logged in to %s", self._base)

    async def _get_account_page(self, path: str) -> str:
        """GET a patron page, (re)logging in if the session has expired."""
        async with self._lock:
            if not self._logged_in:
                await self._login()
            final_url, html = await self._request("GET", self._url(path))
            if "logon.aspx" in final_url.path.lower() or parsers.is_login_page(html):
                _LOGGER.debug("Session expired, logging in again")
                await self._login()
                final_url, html = await self._request("GET", self._url(path))
                if parsers.is_login_page(html):
                    raise PolarisAuthError("Session could not be established")
            return html

    # -- public API -------------------------------------------------------- #

    async def get_checkouts(self) -> list[Checkout]:
        html = await self._get_account_page("patronaccount/itemsout.aspx")
        return await self._parse(parsers.parse_checkouts, html)

    async def get_holds(self) -> list[Hold]:
        html = await self._get_account_page("patronaccount/requests.aspx")
        return await self._parse(parsers.parse_holds, html, self._status_overrides)

    async def get_account(self) -> Account:
        # Sequential on purpose: WebForms sessions don't like concurrent requests.
        checkouts = await self.get_checkouts()
        holds = await self.get_holds()
        return Account(checkouts=checkouts, holds=holds)

    async def get_title_info(self, bib_id: str, *, availability: bool = True) -> TitleInfo:
        """Public title record: author, ISBNs, copies owned, current requests,
        and (optionally) per-branch copies available. No login needed.

        Costs 1 request, +1 with ``availability``. The availability endpoint only
        works after the title page has been opened in the same session.
        """
        async with self._lock:
            if not self._catalog_verified:  # resolve homepage URL -> catalog
                await self._get_logon_page()
            page_url = self._url("search/title.aspx").update_query(pos="1", cn=str(bib_id))
            _, html = await self._request("GET", page_url)
            info = await self._parse(parsers.parse_title_page, html, str(bib_id))
            if availability:
                rel = parsers.find_availability_url(html) or (
                    f"components/ajaxavailability.aspx?fp=0&level=local&morelink=0"
                    f"&pos=1&bibid={bib_id}&displayAeonOnly=0"
                )
                _, avail = await self._request("GET", page_url.join(URL(rel)))
                info.branches = await self._parse(parsers.parse_availability, avail)
                info.copies = await self._parse(parsers.parse_copies, avail)
                info.copies_available = sum(b.available for b in info.branches)
            return info

    async def get_copy_status(self, bib_id: str) -> TitleInfo:
        """On-demand breakdown for any title: per-copy status counts
        (``info.copies``), per-branch availability, author, ISBN, requests.

        Public, no login. 2 requests. Same as ``get_title_info(bib_id)``.
        """
        return await self.get_title_info(bib_id, availability=True)

    async def get_titles(
        self,
        bib_ids: Iterable[str | None],
        *,
        copy_details_for: Iterable[str | None] = (),
        batch_size: int = 50,
    ) -> dict[str, TitleInfo]:
        """Brief records for many titles at once (no login needed).

        Uses one Boolean search ``CN=a OR CN=b ...`` per batch: 2 requests per
        batch regardless of size. For ids in ``copy_details_for`` it also reads
        the per-copy status list (``info.copies``, ``info.branches``): +1
        request each, using the search just made. Returns ``{bib_id: TitleInfo}``;
        ids the catalog doesn't return are missing from the dict.
        """
        want_copies = {str(b) for b in copy_details_for if b}
        ids = list(dict.fromkeys(str(b) for b in bib_ids if b))
        found: dict[str, TitleInfo] = {}
        async with self._lock:
            if ids and not self._catalog_verified:
                await self._get_logon_page()
            for i in range(0, len(ids), batch_size):
                chunk = ids[i : i + batch_size]
                search = self._url("search/searchresults.aspx").update_query(
                    type="Boolean", term=" OR ".join(f"CN={c}" for c in chunk), by="KW",
                    sort="MP", limit="TOM=*", query="", page="0",
                )
                await self._request("GET", search)
                results_url = self._base.join(URL("search/components/ajaxResults.aspx")).with_query(
                    page="1", hpp=str(max(len(chunk), 10))
                )
                _, html = await self._request("GET", results_url)
                for info in await self._parse(parsers.parse_search_results, html):
                    if info.bib_id in chunk:
                        found[info.bib_id] = info
                for bib in [b for b in chunk if b in want_copies and b in found]:
                    info = found[bib]
                    avail_url = self._base.join(
                        URL("search/components/ajaxavailability.aspx")
                    ).with_query(fp="0", level="local", morelink="0", pos=info.result_pos or "1",
                                 bibid=bib, displayAeonOnly="0")
                    _, avail = await self._request("GET", avail_url)
                    info.copies = await self._parse(parsers.parse_copies, avail)
                    info.branches = await self._parse(parsers.parse_availability, avail)
        return found

    async def get_item_details(self, checkout: Checkout) -> ItemDetails | None:
        """Checkout date, loaning branch, barcode, renewal blocks for one item.

        1 request. Returns None if the row had no Item Details link.
        """
        if not checkout.details_url:
            return None
        html = await self.fetch_details_page(checkout.details_url)
        return await self._parse(parsers.parse_item_details, html)

    async def get_request_details(self, hold: Hold) -> RequestDetails | None:
        """Date placed, activation and expiration dates for one request.

        1 request. Returns None if the row had no information link.
        """
        if not hold.details_url:
            return None
        html = await self.fetch_details_page(hold.details_url)
        return await self._parse(parsers.parse_request_details, html, self._status_overrides)

    async def fetch_details_page(self, details_url: str) -> str:
        """Raw HTML of an Item Details / request information page (logged in).

        Logs in again once if the session has expired, like account pages.
        """
        async with self._lock:
            if not self._logged_in:
                await self._login()
            url = self._url("patronaccount/itemsout.aspx").join(URL(details_url))
            final_url, html = await self._request("GET", url)
            if "logon.aspx" in final_url.path.lower() or parsers.is_login_page(html):
                _LOGGER.debug("Session expired, logging in again")
                await self._login()
                _, html = await self._request("GET", url)
                if parsers.is_login_page(html):
                    raise PolarisAuthError("Session could not be established")
            return html

    async def fetch_raw(self, path: str) -> str:
        """Return raw HTML for a patron page (debugging / fixture capture)."""
        return await self._get_account_page(path)

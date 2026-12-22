"""HTML -> model parsers for Polaris PowerPAC patron account pages.

PowerPAC renders account data as ASP.NET GridView tables. Column order and
presence vary between libraries and versions, so columns are located by
*header text* rather than position.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date

from bs4 import BeautifulSoup, Tag

from .exceptions import PolarisParseError
from .models import (
    BranchAvailability,
    CopyCounts,
    CopyStatus,
    Checkout,
    Hold,
    HoldStatus,
    ItemDetails,
    RequestDetails,
    TitleInfo,
)

_WS = re.compile(r"\s+")
_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
_POSITION_RE = re.compile(r"(\d+)\s*(?:of|/)\s*(\d+)", re.I)

# header keyword -> canonical key  (first match wins, checked in order)
_CHECKOUT_COLS = [
    ("renew", "renewals"),
    ("due", "due"),
    ("call", "call_number"),
    ("owning", "owning_library"),
    ("library", "owning_library"),
    ("format", "format"),
    ("type", "format"),
    ("title", "title"),
    ("author", "author"),
]
_HOLD_COLS = [
    ("request date", "requested"),
    ("date requested", "requested"),
    ("requested on", "requested"),
    ("placed", "requested"),
    ("activation", "requested"),
    ("pickup by", "pickup_by"),
    ("held until", "pickup_by"),
    ("pickup", "pickup_location"),
    ("location", "pickup_location"),
    ("library", "pickup_location"),
    ("expir", "expires"),
    ("position", "position"),
    ("queue", "position"),
    ("status", "status"),
    ("format", "format"),
    ("type", "format"),
    ("title", "title"),
    ("author", "author"),
]

# Exact (whole-label) matches, checked first. These are standard Polaris labels.
# Libraries can rename them; pass ``status_overrides`` for catalogs where a
# label means something else (e.g. one that shows "Active" for "item found").
_STATUS_LABELS: dict[str, HoldStatus] = {
    "requested": HoldStatus.ACTIVE,
    "active": HoldStatus.ACTIVE,
    "pending": HoldStatus.PENDING,
    "located": HoldStatus.PENDING,
    "shipped": HoldStatus.IN_TRANSIT,
    "in transit": HoldStatus.IN_TRANSIT,
    "in-transit": HoldStatus.IN_TRANSIT,
    "held": HoldStatus.READY,
    "ready for pickup": HoldStatus.READY,
    "inactive": HoldStatus.INACTIVE,
    "suspended": HoldStatus.INACTIVE,
    "unclaimed": HoldStatus.UNCLAIMED,
    "not supplied": HoldStatus.NOT_SUPPLIED,
    "expired": HoldStatus.EXPIRED,
    "cancelled": HoldStatus.CANCELLED,
    "canceled": HoldStatus.CANCELLED,
}

# Fallback keyword matches (order matters: "inactive" before "active").
_STATUS_MAP = [
    ("not supplied", HoldStatus.NOT_SUPPLIED),
    ("transit", HoldStatus.IN_TRANSIT),
    ("shipped", HoldStatus.IN_TRANSIT),
    ("held", HoldStatus.READY),
    ("ready", HoldStatus.READY),
    ("pickup", HoldStatus.READY),
    ("pick up", HoldStatus.READY),
    ("unclaimed", HoldStatus.UNCLAIMED),
    ("inactive", HoldStatus.INACTIVE),
    ("suspend", HoldStatus.INACTIVE),
    ("pending", HoldStatus.PENDING),
    ("request", HoldStatus.ACTIVE),
    ("located", HoldStatus.PENDING),
    ("active", HoldStatus.ACTIVE),
    ("expired", HoldStatus.EXPIRED),
    ("cancel", HoldStatus.CANCELLED),
]

# An explicit "nothing here" message. Must mention the list type, so unrelated
# text elsewhere on the page ("there are no fines") can't hide a parse failure.
_EMPTY_RE = re.compile(
    r"\b(?:you have no|you do not have any|there are no|no)\s+"
    r"(?:(?:current|active|outstanding)\s+)?"
    r"(?:items?(?:\s+(?:out|checked out))?|checkouts?|requests?|holds?|reserves?)\b",
    re.I,
)
_LABEL_RE = re.compile(r"^[^\d(\[:\-–,]+")  # noqa: RUF001 - en dash intended


def _text(el: Tag | None) -> str:
    return _WS.sub(" ", el.get_text(" ", strip=True)).strip() if el else ""


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    m = _DATE_RE.search(value)
    if not m:
        return None
    mo, d, y = (int(g) for g in m.groups())
    if y < 100:
        y += 2000
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _normalize_label(text: str) -> str:
    m = _LABEL_RE.match(text.strip())
    return _WS.sub(" ", (m.group() if m else text)).strip().lower()


def parse_hold_status(
    text: str, overrides: dict[str, HoldStatus] | None = None
) -> HoldStatus:
    """Map a status label to HoldStatus.

    Order: ``overrides`` (exact label) -> standard labels -> keyword fallback.
    Trailing detail such as "Active (3 of 12)" or "Held: 12/18/2025" is ignored
    for exact matching.
    """
    label = _normalize_label(text)
    if overrides:
        norm = {_normalize_label(k): HoldStatus(v) for k, v in overrides.items()}
        if label in norm:
            return norm[label]
    if label in _STATUS_LABELS:
        return _STATUS_LABELS[label]
    low = text.lower()
    for key, status in _STATUS_MAP:
        if key in low:
            return status
    return HoldStatus.UNKNOWN


def is_login_page(html: str) -> bool:
    return "textboxBarcodeUsername" in html and "textboxPassword" in html


def find_catalog_link(html: str, page_url: str) -> str | None:
    """Find a link to a Polaris PowerPAC catalog on e.g. a library homepage."""
    from urllib.parse import urljoin

    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, str(a["href"]).strip())
        low = href.lower()
        if not low.startswith(("http://", "https://")) or "/polaris/" not in low:
            continue
        score = ("ctx=" in low) * 2 + ("patronaccount" in low or "logon.aspx" in low)
        candidates.append((score, href))
    if not candidates:
        return None
    return str(max(candidates, key=lambda c: c[0])[1])


def login_error_message(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    for sel in (".message-panel", ".alert-danger", ".error"):
        el = soup.select_one(sel)
        if el and _text(el):
            return _text(el)
    return None


def hidden_form_fields(html: str) -> dict[str, str]:
    """Collect ASP.NET hidden fields (__VIEWSTATE etc.) from the main form."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id="formMain") or soup
    return {
        str(inp["name"]): str(inp.get("value") or "")
        for inp in form.find_all("input", type="hidden")
        if inp.get("name")
    }


# --------------------------------------------------------------------------- #
# Generic table extraction
# --------------------------------------------------------------------------- #

def _map_headers(headers: list[str], spec: list[tuple[str, str]]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    used: set[str] = set()
    for idx, h in enumerate(headers):
        low = h.lower()
        for kw, key in spec:
            if kw in low and key not in used:
                mapping[idx] = key
                used.add(key)
                break
    return mapping


def _find_grid(
    soup: BeautifulSoup, spec: list[tuple[str, str]], required: set[str]
) -> tuple[dict[int, str], list[list[Tag]], Tag, list[str]] | None:
    best: tuple[int, dict[int, str], list[list[Tag]], Tag, list[str]] | None = None
    for table in soup.find_all("table"):
        rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
        if not rows:
            continue
        header_row = next((r for r in rows if r.find("th")), rows[0])
        headers = [_text(c) for c in header_row.find_all(["th", "td"], recursive=False)]
        mapping = _map_headers(headers, spec)
        if not required <= set(mapping.values()):
            continue
        body: list[list[Tag]] = []
        for r in rows:
            if r is header_row:
                continue
            cells = list(r.find_all(["td", "th"], recursive=False))
            if len(cells) == len(headers) and _text(r):
                body.append(cells)
        score = len(mapping)
        if best is None or score > best[0]:
            best = (score, mapping, body, table, headers)
    return best[1:] if best else None


def _cell_value(cell: Tag) -> str:
    """Cell text without the responsive-layout label PowerPAC repeats in cells.

    PowerPAC 7 renders e.g. ``<td>Due date <span>11/18/2026</span></td>``.
    If the cell has loose label text plus span(s), return only the spans.
    """
    spans = [s for s in cell.find_all("span", recursive=False) if _text(s)]
    loose = "".join(
        str(c) for c in cell.children if isinstance(c, str)
    ).strip()
    if spans and loose:
        return " ".join(_text(s) for s in spans)
    return _text(cell)


def _strip_label(value: str, header: str) -> str:
    """Drop a repeated column label: "Status Active" -> "Active"."""
    if header and value.lower().startswith(header.lower()):
        return value[len(header):].strip(" :")
    return value


def _row_dict(
    cells: list[Tag], mapping: dict[int, str], headers: list[str] | None = None
) -> tuple[dict[str, str], dict[str, Tag]]:
    vals, tags = {}, {}
    for idx, key in mapping.items():
        # Title cells mix a link with loose author text ("Title by Author"),
        # so they keep their full text.
        value = _text(cells[idx]) if key == "title" else _cell_value(cells[idx])
        if key != "title" and headers and idx < len(headers):
            value = _strip_label(value, headers[idx])
        vals[key] = value
        tags[key] = cells[idx]
    return vals, tags


def _split_title_author(cell: Tag | None, text: str) -> tuple[str, str | None]:
    """Title cells usually hold a link (title) followed by the author."""
    if cell is not None:
        link = cell.find("a")
        if link and _text(link):
            title = _text(link)
            rest = text.replace(title, "", 1).strip(" /;:-")
            rest = re.sub(r"^by\s+", "", rest, flags=re.I).strip()
            return title, rest or None
    m = re.match(r"(.+?)\s+(?:/|by)\s+(.+)", text, re.I)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return text, None


def _cover(cells: list[Tag]) -> str | None:
    for c in cells:
        img = c.find("img", src=re.compile(r"syndetics|cover|jacket", re.I))
        if img:
            return str(img["src"])
    return None


_CN_RE = re.compile(r"[?&](?:cn|ControlNumber|bibid)=(\d+)", re.I)
_ISBN_RE = re.compile(r"[?&/]isbn=([\dXx]{10,13})")
_UPC_RE = re.compile(r"[?&/]upc=(\d{8,14})", re.I)


def _row_identifiers(cells: list[Tag]) -> dict[str, str | None]:
    """Title record number from links/scripts, ISBN/UPC from cover image URLs."""
    found: dict[str, str | None] = {"bib_id": None, "isbn": None, "upc": None}
    for c in cells:
        for el in c.find_all(["a", "img", "input"]):
            for attr in ("href", "src", "onclick", "value"):
                v = str(el.get(attr) or "")
                if not found["bib_id"] and (m := _CN_RE.search(v)):
                    found["bib_id"] = m.group(1)
                if not found["isbn"] and (m := _ISBN_RE.search(v)):
                    found["isbn"] = m.group(1).upper()
                if not found["upc"] and (m := _UPC_RE.search(v)):
                    found["upc"] = m.group(1)
    return found


# "(as of 12/11/2026)" or "(since 12/11/2026)": when the status last changed
_AS_OF_RE = re.compile(r"(?:as\s+of|since)\s+(\d{1,2}/\d{1,2}/\d{2,4})", re.I)
_UNTIL_RE = re.compile(r"(?:until|through|thru|pick\s*up\s*by|by)\s+(\d{1,2}/\d{1,2}/\d{2,4})", re.I)
_DETAIL_LINK_TEXT = ("detail", "information link")
_JS_URL_RE = re.compile(r"""['"]([^'"]*\.aspx[^'"]*)['"]""", re.I)


def _details_link(cells: list[Tag]) -> str | None:
    """URL of the row's "Item Details" link (plain href or inside javascript:)."""
    for c in cells:
        for a in c.find_all("a"):
            if not any(k in _text(a).lower() for k in _DETAIL_LINK_TEXT):
                continue
            for attr in ("href", "onclick", "data-url", "data-href"):
                v = str(a.get(attr) or "").strip()
                if not v or v == "#":
                    continue
                if v.lower().startswith("javascript:") or attr == "onclick":
                    m = _JS_URL_RE.search(v)
                    if m:
                        return m.group(1)
                    continue
                return v
    return None


_RECID_RE = re.compile(r"[?&]RecID=(\d+)", re.I)
_REQID_RE = re.compile(r"[?&]ReqID=(\d+)", re.I)


def _row_id(cells: list[Tag]) -> str | None:
    for c in cells:
        cb = c.find("input", type="checkbox")
        if cb and cb.get("value") not in (None, "", "on"):
            return str(cb["value"])
    return None


def _looks_empty(soup: BeautifulSoup) -> bool:
    """True only if the page says the list is empty AND has no title-ish table.

    A table with a "Title" header that we couldn't map means the layout
    changed; that must be an error, not a silent empty list.
    """
    for th in soup.find_all("th"):
        if "title" in _text(th).lower():
            return False
    main = soup.find(id=re.compile("BodyMainContent")) or soup.body or soup
    return bool(_EMPTY_RE.search(_text(main)))


# --------------------------------------------------------------------------- #
# Public parsers
# --------------------------------------------------------------------------- #

def find_checkouts_table(soup: BeautifulSoup) -> Tag | None:
    grid = _find_grid(soup, _CHECKOUT_COLS, {"title", "due"})
    return grid[2] if grid else None


def find_holds_table(soup: BeautifulSoup) -> Tag | None:
    grid = _find_grid(soup, _HOLD_COLS, {"title", "status"})
    return grid[2] if grid else None


_PAGER_RE = re.compile(r"\bpage\s+\d+\s+of\s+(\d+)\b", re.I)


def _check_not_paginated(soup: BeautifulSoup, what: str) -> None:
    """Refuse partial lists: a paged list would make unlisted books look returned."""
    main = soup.find(id=re.compile("BodyMainContent")) or soup.body or soup
    m = _PAGER_RE.search(_text(main))
    if m and int(m.group(1)) > 1:
        raise PolarisParseError(f"{what} list is split over {m.group(1)} pages; not supported")


def parse_checkouts(html: str) -> list[Checkout]:
    soup = BeautifulSoup(html, "html.parser")
    _check_not_paginated(soup, "Items out")
    grid = _find_grid(soup, _CHECKOUT_COLS, {"title", "due"})
    if grid is None:
        if _looks_empty(soup):
            return []
        raise PolarisParseError("Could not find items-out table")
    mapping, rows, _, headers = grid
    # Rows that can be renewed get a selection checkbox; if *no* row has one,
    # the catalog isn't signalling renewability this way.
    has_cb = [any(c.find("input", type="checkbox") for c in cells) for cells in rows]
    signals_renew = any(has_cb)
    out = []
    for cells, cb in zip(rows, has_cb, strict=True):
        vals, tags = _row_dict(cells, mapping, headers)
        title, author = _split_title_author(tags.get("title"), vals.get("title", ""))
        if not title:
            continue
        renew = re.search(r"\d+", vals.get("renewals", ""))
        out.append(
            Checkout(
                title=title,
                author=clean_author(vals.get("author") or author),
                due_date=parse_date(vals.get("due")),
                format=vals.get("format") or None,
                renewals_left=int(renew.group()) if renew else None,
                can_renew=cb if signals_renew else None,
                **_row_identifiers(cells),
                call_number=vals.get("call_number") or None,
                owning_library=vals.get("owning_library") or None,
                details_url=(link := _details_link(cells)),
                item_id=_row_id(cells) or ((m := _RECID_RE.search(link or "")) and m.group(1)) or None,
                cover_url=_cover(cells),
                raw=vals,
            )
        )
    return out


def parse_holds(
    html: str, status_overrides: dict[str, HoldStatus] | None = None
) -> list[Hold]:
    soup = BeautifulSoup(html, "html.parser")
    _check_not_paginated(soup, "Requests")
    grid = _find_grid(soup, _HOLD_COLS, {"title", "status"})
    if grid is None:
        if _looks_empty(soup):
            return []
        raise PolarisParseError("Could not find requests table")
    mapping, rows, _, headers = grid
    out = []
    for cells in rows:
        vals, tags = _row_dict(cells, mapping, headers)
        title, author = _split_title_author(tags.get("title"), vals.get("title", ""))
        if not title:
            continue
        status_text = vals.get("status", "")
        status = parse_hold_status(status_text, status_overrides)
        pos = _POSITION_RE.search(vals.get("position", "") or status_text)
        pickup_by = parse_date(vals.get("pickup_by"))
        if pickup_by is None and status is HoldStatus.READY:
            m = _UNTIL_RE.search(status_text)
            pickup_by = parse_date(m.group(1)) if m else None
        as_of = _AS_OF_RE.search(status_text)
        info_link = next((a for c in cells for a in c.find_all("a")
                          if "information link" in _text(a).lower()), None)
        link_id = re.search(r"(\d{5,})\s*$", _text(info_link)) if info_link else None
        out.append(
            Hold(
                title=title,
                author=clean_author(vals.get("author") or author),
                status=status,
                status_text=status_text,
                format=vals.get("format") or None,
                pickup_location=vals.get("pickup_location") or None,
                queue_position=int(pos.group(1)) if pos else None,
                queue_length=int(pos.group(2)) if pos else None,
                pickup_by=pickup_by,
                expires=parse_date(vals.get("expires")),
                requested_date=parse_date(vals.get("requested")),
                status_date=parse_date(as_of.group(1)) if as_of else None,
                details_url=(link := _details_link(cells)),
                hold_id=(_row_id(cells)
                         or ((m := _REQID_RE.search(link or "")) and m.group(1))
                         or (link_id.group(1) if link_id else None)),
                **_row_identifiers(cells),
                cover_url=_cover(cells),
                raw=vals,
            )
        )
    return out



# --------------------------------------------------------------------------- #
# Public title page + availability
# --------------------------------------------------------------------------- #

_ISBN_TEXT_RE = re.compile(r"\b(97[89]\d{10}|\d{9}[\dX])\b")
_INT_RE = re.compile(r"\d[\d,]*")
_AVAIL_RE = re.compile(r"\((\d+)\s+of\s+(\d+)\s+available\)", re.I)
_AVAIL_URL_RE = re.compile(r"""['"]([^'"]*ajaxavailability\.aspx[^'"]*)['"]""", re.I)


def _int(value: str | None) -> int | None:
    m = _INT_RE.search(value or "")
    return int(m.group().replace(",", "")) if m else None


_ROLE_RE = re.compile(
    r"[,\s]+(?:author|editor|illustrator|writer|narrator|translator|creator|contributor)\.?\s*$", re.I)
_LIFE_DATES_RE = re.compile(r"[,\s]+(?:\d{3,4}\??-(?:\d{3,4})?\??|b\.\s*\d{4}|d\.\s*\d{4})\.?\s*$")


def clean_author(value: str | None) -> str | None:
    """Tidy a catalog heading: "Austen, Jane, 1775-1817" -> "Austen, Jane"."""
    if not value:
        return None
    a = value.strip()
    for _ in range(3):  # roles and dates can be stacked in either order
        a = _ROLE_RE.sub("", a)
        a = _LIFE_DATES_RE.sub("", a).strip()
    # trailing period, but keep it after a single initial ("White, Dana K.")
    if a.endswith(".") and not re.search(r"\b[A-Z]\.$", a):
        a = a[:-1]
    return a.strip(" ,") or None


def parse_title_page(html: str, bib_id: str) -> TitleInfo:
    """Parse ``search/title.aspx`` label/value rows ("Author:", "Copies owned:", ...)."""
    soup = BeautifulSoup(html, "html.parser")
    fields: dict[str, str] = {}
    for label in soup.find_all("td"):
        text = _text(label)
        if not text.endswith(":") or len(text) > 40:
            continue
        value = label.find_next_sibling("td")
        if value is not None and text[:-1].lower() not in fields:
            fields[text[:-1].strip().lower()] = _text(value)
    if not fields:
        raise PolarisParseError("Could not find title details")

    title = fields.get("title")
    if title:
        title = re.split(r"\s+/\s+", title, maxsplit=1)[0].strip()  # drop "/ statement of resp."
    author = clean_author(fields.get("author"))
    isbns: list[str] = []
    for m in _ISBN_TEXT_RE.finditer(fields.get("isbn", "")):
        if m.group(1) not in isbns:
            isbns.append(m.group(1))
    return TitleInfo(
        bib_id=fields.get("control number", bib_id).strip() or bib_id,
        title=title or None,
        author=author or None,
        isbns=isbns,
        format=fields.get("format") or None,
        year=fields.get("year") or None,
        series=fields.get("series") or None,
        copies_owned=_int(fields.get("copies owned")),
        current_requests=_int(fields.get("current requests")),
        raw=fields,
    )


def find_availability_url(html: str) -> str | None:
    m = _AVAIL_URL_RE.search(html)
    return m.group(1).replace("&amp;", "&") if m else None


_COPY_STATUS_WORDS: list[tuple[str, CopyStatus]] = [
    ("on order", CopyStatus.ON_ORDER), ("on-order", CopyStatus.ON_ORDER),
    ("process", CopyStatus.IN_PROCESSING),
    ("transit", CopyStatus.IN_TRANSIT), ("transferred", CopyStatus.IN_TRANSIT),
    ("missing", CopyStatus.MISSING), ("lost", CopyStatus.MISSING),
    ("claim", CopyStatus.MISSING), ("withdrawn", CopyStatus.MISSING),
    ("held", CopyStatus.HELD), ("hold shelf", CopyStatus.HELD),
    ("checked out", CopyStatus.CHECKED_OUT), ("out", CopyStatus.CHECKED_OUT),
    ("due", CopyStatus.CHECKED_OUT),
    ("in", CopyStatus.AVAILABLE), ("available", CopyStatus.AVAILABLE),
    ("on shelf", CopyStatus.AVAILABLE),
    ("shelving", CopyStatus.AVAILABLE),   # "Shelving Cart": just returned, being reshelved
]


def copy_status(label: str) -> CopyStatus:
    """Map a catalog copy label ("In", "Out", "On-Order", ...) to CopyStatus."""
    low = _WS.sub(" ", label.lower()).strip()
    for key, status in _COPY_STATUS_WORDS:
        if low == key or (len(key) > 3 and key in low):
            return status
    return CopyStatus.OTHER


def parse_copies(html: str) -> CopyCounts:
    """Per-copy statuses from ``ajaxavailability.aspx``, counted.

    Each copy is a ``tr.piece`` row: call number, local info, status, type.
    """
    if "POWERPAC-ERROR" in html[:200]:
        raise PolarisParseError(f"Availability lookup failed: {html.strip()[:60]}")
    soup = BeautifulSoup(html, "html.parser")
    labels: dict[str, int] = {}
    for tr in soup.find_all("tr", class_="piece"):
        cells = tr.find_all("td", class_="piece", recursive=False)
        if len(cells) < 2:
            continue
        label = _text(cells[1]) or "Unknown"
        labels[label] = labels.get(label, 0) + 1
    counts = CopyCounts(total=sum(labels.values()), labels=labels)
    for label, n in labels.items():
        status = copy_status(label)
        setattr(counts, status.value, getattr(counts, status.value) + n)
    return counts


def parse_availability(html: str) -> list[BranchAvailability]:
    """Parse ``ajaxavailability.aspx``: one "(X of Y available)" per branch."""
    if "POWERPAC-ERROR" in html[:200]:
        raise PolarisParseError(f"Availability lookup failed: {html.strip()[:60]}")
    soup = BeautifulSoup(html, "html.parser")
    out: list[BranchAvailability] = []
    rows = soup.find_all("tr", class_="location")
    for row in rows:
        m = _AVAIL_RE.search(_text(row))
        if not m:
            continue
        name_el = row.find("a") or row
        name = _AVAIL_RE.sub("", _text(name_el)).strip()
        out.append(BranchAvailability(name=name, available=int(m.group(1)), total=int(m.group(2))))
    if not rows:  # unknown markup: fall back to text scan
        text = _text(soup)
        prev_end = 0
        for m in _AVAIL_RE.finditer(text):
            # the branch name is the text between the previous count and this one
            name = text[prev_end : m.start()].strip(" -:|,")
            out.append(BranchAvailability(name=name[-60:], available=int(m.group(1)),
                                          total=int(m.group(2))))
            prev_end = m.end()
    return out


_OF_RE = re.compile(r"(\d[\d,]*)\s*\(\s*of\s*(\d[\d,]*)\s*\)", re.I)
_BOOK_ISBN_RE = re.compile(r"(?:isbn=|novelist-[a-z]+-)(97[89]\d{10}|\d{9}[\dX])", re.I)


def _result_block(link: Tag, links: list[Tag]) -> Tag:
    """Largest ancestor of ``link`` that contains no other result link."""
    block = link
    while (
        (parent := block.parent) is not None
        and parent.name not in ("body", "html", "[document]")
        and not any(o is not link and parent in o.parents for o in links)
    ):
        block = parent
    return block


def parse_search_results(html: str) -> list[TitleInfo]:
    """Parse ``search/components/ajaxResults.aspx`` (brief results).

    Each result yields title, author, ISBN, format, year, series,
    "Available copies: X (of Y)" and "Current requests".
    """
    if "POWERPAC-ERROR" in html[:200]:
        raise PolarisParseError(f"Search failed: {html.strip()[:60]}")
    soup = BeautifulSoup(html, "html.parser")
    # one title link per record: keep the first per cn
    seen: dict[str, Tag] = {}
    for a in soup.find_all("a", href=_CN_RE):
        href = str(a["href"])
        if (m := _CN_RE.search(href)) and "title.aspx" in href.lower():
            seen.setdefault(m.group(1), a)
    links = list(seen.values())
    out: list[TitleInfo] = []
    for cn, link in seen.items():
        block = _result_block(link, links)
        fields: dict[str, str] = {}
        for lab in block.select(".nsm-brief-label"):
            key = _text(lab).rstrip(":").strip().lower()
            val = lab.find_next_sibling()
            if key and val is not None:
                fields.setdefault(key, _text(val))
        author_el = block.select_one(".nsm-brief-primary-author-group")
        author = _text(author_el) if author_el else ""
        author = re.sub(r"^by\s+", "", author, flags=re.I)
        # Label depends on catalog context: "Available copies", "System availability", ...
        avail = next((m for k, v in fields.items() if "availab" in k and (m := _OF_RE.search(v))), None)
        requests = next((v for k, v in fields.items() if "request" in k or k.endswith("holds")), None)
        isbns = list(dict.fromkeys(m.group(1).upper() for m in _BOOK_ISBN_RE.finditer(str(block))))
        pos_m = re.search(r"[?&]pos=(\d+)", str(link.get("href") or ""))
        out.append(TitleInfo(
            bib_id=cn,
            result_pos=pos_m.group(1) if pos_m else None,
            title=_text(link) or None,
            author=clean_author(author),
            isbns=isbns,
            format=fields.get("format") or None,
            year=fields.get("year") or None,
            series=fields.get("series") or None,
            copies_available=int(avail.group(1).replace(",", "")) if avail else None,
            copies_owned=int(avail.group(2).replace(",", "")) if avail else None,
            current_requests=_int(requests),
            raw=fields,
        ))
    return out


def _label_rows(html: str, what: str) -> tuple[dict[str, str], dict[str, Tag]]:
    """Label/value table rows: ``<tr><td>Label</td><td/><td>Value</td></tr>``."""
    soup = BeautifulSoup(html, "html.parser")
    fields: dict[str, str] = {}
    tags: dict[str, Tag] = {}
    for tr in soup.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 2:
            continue
        label = _text(cells[0]).rstrip(":").strip().lower()
        values = [c for c in cells[1:] if _text(c)]
        if not label or not values or label in fields:
            continue
        fields[label] = _text(values[-1])
        tags[label] = values[-1]
    if not fields:
        raise PolarisParseError(f"Could not find {what}")
    return fields, tags


def _picker(fields: dict[str, str]) -> Callable[..., str | None]:
    def pick(*keys: str) -> str | None:
        for k in keys:
            for label, v in fields.items():
                if k in label:
                    return v or None
        return None
    return pick


def parse_item_details(html: str) -> ItemDetails:
    """Parse the patron "Item Details" page: label/value table rows."""
    fields, tags = _label_rows(html, "item details")
    pick = _picker(fields)

    reasons: list[str] = []
    renew_key = next((k for k in fields if "renewal" in k), None)
    if renew_key:
        reasons = [_text(li) for li in tags[renew_key].find_all("li") if _text(li)]
    return ItemDetails(
        title=fields.get("title") or None,
        author=clean_author(fields.get("author")),
        publisher=fields.get("publisher") or None,
        format=fields.get("format") or None,
        item_barcode=pick("item barcode", "barcode"),
        call_number=pick("call number"),
        owning_library=pick("owning"),
        loaning_branch=pick("loaning", "checked out at", "checkout branch"),
        checkout_date=parse_date(pick("date of checkout", "checkout date", "checked out")),
        due_date=parse_date(pick("due")),
        requested_date=parse_date(pick("request")),
        renewals_permitted=_int(fields.get(renew_key)) if renew_key else None,
        renewal_blocked_reasons=reasons,
        raw=fields,
    )


_BRACKET_DATE_RE = re.compile(r"\[\s*(\d{1,2}/\d{1,2}/\d{2,4})\s*\]")


def parse_request_details(
    html: str, status_overrides: dict[str, HoldStatus] | None = None
) -> RequestDetails:
    """Parse the per-request information page (Date Placed, Expiration, ...)."""
    fields, _ = _label_rows(html, "request details")
    pick = _picker(fields)
    status_text = fields.get("status")
    sd = _BRACKET_DATE_RE.search(status_text or "") or _AS_OF_RE.search(status_text or "")
    isbns = list(dict.fromkeys(m.group(1) for m in _ISBN_TEXT_RE.finditer(pick("isbn") or "")))
    return RequestDetails(
        title=fields.get("title") or None,
        author=clean_author(fields.get("author")),
        isbns=isbns,
        format=fields.get("format") or None,
        series=(fields.get("series") or "").rstrip(".") or None,
        status=parse_hold_status(status_text, status_overrides) if status_text else HoldStatus.UNKNOWN,
        status_text=status_text,
        status_date=parse_date(sd.group(1)) if sd else None,
        placed_date=parse_date(pick("date placed", "placed", "request date", "date requested")),
        activation_date=parse_date(pick("activation")),
        expiration_date=parse_date(pick("expiration", "expires")),
        pickup_location=pick("pickup"),
        process=pick("process"),
        raw=fields,
    )

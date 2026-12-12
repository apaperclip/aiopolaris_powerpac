"""Reduce a patron account page to a shareable test fixture.

Strategy is *allow-list*, not deny-list: keep only the data table the parser
reads, strip every attribute that isn't needed for parsing, then redact
anything that still looks personal. Everything else on the page (header with
your name, account summary, nav, scripts, hidden form state) is discarded.
"""

from __future__ import annotations

import copy
import re
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any
from dataclasses import dataclass, field

from bs4 import BeautifulSoup, Comment, Tag
from bs4.element import PageElement

from . import parsers

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?:\+?1[\s.-]?)?\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b")
_LONG_NUMBER = re.compile(r"\d{10,}")  # card barcodes (usually 14), account numbers
_STREET = re.compile(
    r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?[A-Z][\w.]*(?:\s+[A-Z][\w.]*){0,3}\s+"
    r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Ct|Court|Blvd|Way|Pl|Place|Cir|Circle|Pkwy)\b\.?",
)
_COVER = re.compile(r"syndetics|cover|jacket", re.I)
# Long numbers after these labels identify a book or library copy, not a person.
_ITEM_BARCODE_LABEL = re.compile(
    r"\b(?:item\s*barcode|isbn|issn|upc|ean|lccn|oclc|control\s*number)\b", re.I)

_KEEP_TAGS = {"table", "thead", "tbody", "tr", "th", "td", "a", "img", "input",
              "span", "div", "br", "b", "strong", "i", "em", "p"}
_KEEP_ATTRS = {"th": {"colspan", "rowspan"}, "td": {"colspan", "rowspan"}}

TableFinder = Callable[[BeautifulSoup], Tag | None]
FINDERS: dict[str, tuple[TableFinder, Callable[[str], list[Any]]]] = {
    "itemsout": (parsers.find_checkouts_table, parsers.parse_checkouts),
    "requests": (parsers.find_holds_table, parsers.parse_holds),
}


@dataclass
class ScrubReport:
    kind: str
    found_table: bool = False
    headers: list[str] = field(default_factory=list)
    rows_before: int = 0
    rows_after: int = 0
    redactions: Counter[str] = field(default_factory=Counter)

    def summary(self) -> str:
        if not self.found_table:
            return (f"{self.kind}: no data table recognised. Nothing written. "
                    "(Empty list, or the page layout differs.)")
        red = ", ".join(f"{k}={v}" for k, v in sorted(self.redactions.items()) if v) or "none"
        ok = "OK" if self.rows_before == self.rows_after else "MISMATCH - parser output changed!"
        return (f"{self.kind}: kept 1 table, columns={self.headers}, "
                f"rows {self.rows_before}->{self.rows_after} [{ok}]; redacted: {red}")


class _Redactor:
    def __init__(self, terms: Iterable[str], counts: Counter[str]) -> None:
        terms = sorted({t.strip() for t in terms if t and len(t.strip()) >= 2}, key=len, reverse=True)
        self._terms = re.compile("|".join(map(re.escape, terms)), re.I) if terms else None
        self._counts = counts

    def _sub(self, pattern: re.Pattern[str], label: str, text: str) -> str:
        text, n = pattern.subn(f"[{label}]", text)
        self._counts[label] += n
        return text

    def __call__(self, text: str, keep_long_numbers: bool = False) -> str:
        # Explicit terms (your card number, name) are always redacted first,
        # so they can't survive under an "Item Barcode" label.
        if self._terms:
            text = self._sub(self._terms, "REDACTED", text)
        text = self._sub(_EMAIL, "EMAIL", text)
        text = self._sub(_PHONE, "PHONE", text)
        text = self._sub(_STREET, "ADDRESS", text)
        if keep_long_numbers:
            return text
        return self._sub(_LONG_NUMBER, "NUMBER", text)


def _redact_strings(root: Tag, redact: _Redactor) -> None:
    """Redact text nodes in document order.

    Long numbers are kept when they belong to an "Item Barcode" label: either
    in the same text ("Item Barcode: 3123...") or the label is the previous
    non-empty text node (``<dt>Item Barcode</dt><dd>3123...</dd>``) or the
    column header of the cell.
    """
    prev = ""
    for s in list(root.find_all(string=True)):
        text = str(s)
        if not text.strip():
            continue
        keep = bool(_ITEM_BARCODE_LABEL.search(text) or _ITEM_BARCODE_LABEL.search(prev)
                    or _ITEM_BARCODE_LABEL.search(_column_header(s)))
        new = redact(text, keep_long_numbers=keep)
        if new != text:
            s.replace_with(new)
        prev = text


def _column_header(node: PageElement) -> str:
    cell = node.find_parent(["td", "th"])
    row = cell.find_parent("tr") if cell else None
    table = row.find_parent("table") if row else None
    if not table or row is None or cell is None:
        return ""
    idx = row.find_all(["td", "th"], recursive=False).index(cell)
    header = table.find("tr")
    cells = header.find_all(["td", "th"], recursive=False) if header else []
    return parsers._text(cells[idx]) if idx < len(cells) else ""


def _clean_tag(tag: Tag, redact: _Redactor, counts: Counter[str]) -> None:
    attrs = dict(tag.attrs)
    tag.attrs = {k: v for k, v in attrs.items() if k in _KEEP_ATTRS.get(tag.name, ())}
    if tag.name == "a":
        # keep only the title record number; it identifies the book, not you
        m = parsers._CN_RE.search(str(attrs.get("href", "")) + " " + str(attrs.get("onclick", "")))
        tag["href"] = f"title.aspx?cn={m.group(1)}" if m else "#"
    elif tag.name == "img":
        src = str(attrs.get("src", ""))
        if _COVER.search(src):
            # keep the book's ISBN/UPC (identifies the book, not you)
            ids = [f"{k}={m.group(1)}" for k, rx in (("isbn", parsers._ISBN_RE), ("upc", parsers._UPC_RE))
                   if (m := rx.search(src))]
            tag["src"] = "cover.gif" + ("?" + "&".join(ids) if ids else "")
        else:
            tag.decompose()
            return
        if attrs.get("alt"):
            tag["alt"] = redact(str(attrs["alt"]))
    elif tag.name == "input":
        if attrs.get("type") != "checkbox":
            tag.decompose()
            counts["form_fields"] += 1
            return
        tag["type"] = "checkbox"
        if attrs.get("value") not in (None, ""):
            tag["value"] = redact(str(attrs["value"]))
    dropped = set(attrs) - set(tag.attrs)
    if dropped & {"onclick", "onchange", "data-patronid", "title", "id", "name"}:
        counts["attributes"] += 1


def link_shape(url: str | None) -> str | None:
    """URL with every digit run replaced by N, for describing link formats safely."""
    return re.sub(r"\d+", "N", url) if url else None


def scrub_fragment(html: str, extra_terms: Iterable[str] = ()) -> tuple[str, Counter[str]]:
    """Generic scrub for non-table pages (e.g. item details).

    Keeps only the main content area's text structure: drops scripts, styles,
    form fields, nav/header/footer, all attributes, and redacts personal data.
    """
    counts: Counter[str] = Counter()
    redact = _Redactor(extra_terms, counts)
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find(id=re.compile("BodyMainContent")) or soup.find("main") or soup.body or soup
    root = copy.copy(root)
    for comment in root.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    for junk in root.find_all(["script", "style", "noscript", "select", "textarea", "button",
                               "input", "nav", "header", "footer", "iframe", "svg", "img"]):
        junk.decompose()
    for node in root.find_all(True):
        node.attrs = {}
    root.attrs = {}
    _redact_strings(root, redact)
    out = ("<!-- Scrubbed by aiopolaris-powerpac (generic page scrub). Review before sharing. -->\n"
           + str(root) + "\n")
    return out, counts


def scrub_page(html: str, kind: str, extra_terms: Iterable[str] = ()) -> tuple[str | None, ScrubReport]:
    """Return ``(fixture_html or None, report)``. ``kind`` is 'itemsout' or 'requests'."""
    finder, parse = FINDERS[kind]
    report = ScrubReport(kind)
    soup = BeautifulSoup(html, "html.parser")
    table = finder(soup)
    if table is None:
        return None, report
    report.found_table = True
    report.rows_before = len(parse(html))

    table = copy.copy(table)
    redact = _Redactor(extra_terms, report.redactions)

    for comment in table.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    for junk in table.find_all(["script", "style", "noscript", "select", "textarea", "button"]):
        junk.decompose()
    for el in list(table.find_all(True)):
        if el.name not in _KEEP_TAGS:
            el.unwrap()
            continue
        _clean_tag(el, redact, report.redactions)
    table.attrs = {}
    _redact_strings(table, redact)

    out = ("<!-- Scrubbed by aiopolaris-powerpac: only the data table is kept. "
           "Review before sharing. -->\n<html><body>\n" + str(table) + "\n</body></html>\n")
    report.headers = [parsers._text(th) for th in table.find_all("th")]
    report.rows_after = len(parse(out))
    return out, report

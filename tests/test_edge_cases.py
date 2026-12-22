"""Parser, scrubber and model edge cases: odd markup, empty or garbage pages, fallbacks."""

from datetime import date

import pytest

from aiopolaris_powerpac import (
    Account,
    BranchAvailability,
    Checkout,
    CopyCounts,
    Hold,
    HoldStatus,
    PolarisParseError,
    TitleInfo,
    parsers,
)
from aiopolaris_powerpac.models import describe_copies
from aiopolaris_powerpac.scrub import scrub_page

CHECKOUT_HEAD = "<table><tr><th>Title</th><th>Due date</th><th>Renewals available</th></tr>"


# --------------------------------------------------------------------------- #
# Dates and login errors
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("text,expected", [
    (None, None), ("", None), ("no date here", None),
    ("13/45/2026", None), ("2/30/2026", None),                # looks like a date but isn't
    ("1/2/26", date(2026, 1, 2)), ("Due 12/1/2026 at 5pm", date(2026, 12, 1)),
])
def test_parse_date(text, expected):
    assert parsers.parse_date(text) == expected


@pytest.mark.parametrize("html,expected", [
    ('<div class="alert-danger">Bad PIN</div>', "Bad PIN"),
    ('<div class="message-panel"> Uh oh! Try again. </div>', "Uh oh! Try again."),
    ('<div class="error">   </div>', None),
    ("<p>nothing</p>", None),
])
def test_login_error_message(html, expected):
    assert parsers.login_error_message(html) == expected


# --------------------------------------------------------------------------- #
# Account tables
# --------------------------------------------------------------------------- #

def test_best_matching_table_wins_and_bad_rows_are_skipped():
    html = (
        CHECKOUT_HEAD
        + "<tr><td><a href='x'>Real</a></td><td>1/2/2027</td><td>3</td></tr>"
        + "<tr><td>ragged</td></tr>"                       # wrong cell count: skipped
        + "<tr><td></td><td>1/3/2027</td><td>1</td></tr></table>"   # no title: skipped
        + "<table></table>"                                # empty table: ignored
        + "<table><tr><th>Title</th><th>Due date</th></tr><tr><td>Side</td><td>1/1/2027</td></tr></table>"
    )
    items = parsers.parse_checkouts(html)
    assert [(i.title, i.due_date, i.renewals_left) for i in items] == [("Real", date(2027, 1, 2), 3)]
    swapped = html.split("<table></table>")
    side_first = swapped[1] + swapped[0]
    assert [i.title for i in parsers.parse_checkouts(side_first)] == ["Real"]


def test_unrecognised_page_is_an_error_not_an_empty_list():
    with pytest.raises(PolarisParseError, match="items-out"):
        parsers.parse_checkouts("<html><body>Server error</body></html>")
    changed = "<table><tr><th>Weird</th><th>Book Title</th></tr></table> You have no requests."
    with pytest.raises(PolarisParseError, match="requests"):
        parsers.parse_holds(changed)                         # layout changed, don't report zero


def test_empty_message_without_the_usual_container():
    assert parsers.parse_holds("<html><body>You have no requests.</body></html>") == []


@pytest.mark.parametrize("cell,title,author", [
    ("Dune / Herbert, Frank", "Dune", "Herbert, Frank"),
    ("Hyperion by Simmons, Dan", "Hyperion", "Simmons, Dan"),
    ("Just a title", "Just a title", None),
    ("<a href='x'>Linked</a> by Someone, A", "Linked", "Someone, A"),
])
def test_title_and_author_cell_shapes(cell, title, author):
    (item,) = parsers.parse_checkouts(CHECKOUT_HEAD + f"<tr><td>{cell}</td><td>1/2/2027</td><td>1</td></tr></table>")
    assert (item.title, item.author) == (title, author)


def test_hold_cells_without_repeated_label_spans():
    html = (
        "<table><tr><th>Title</th><th>Status</th><th>Position</th><th>Pickup library</th></tr>"
        "<tr><td><a href='title.aspx?cn=5'>Book</a> by Someone, A</td>"
        "<td>Status Active (as of 1/1/2027)</td><td>Position 3 of 9</td><td>Pickup library Main</td></tr></table>"
    )
    (h,) = parsers.parse_holds(html)
    assert h.status_text == "Active (as of 1/1/2027)" and h.status_date == date(2027, 1, 1)
    assert (h.queue_position, h.queue_length, h.pickup_location) == (3, 9, "Main")
    assert (h.title, h.author, h.bib_id) == ("Book", "Someone, A", "5")


@pytest.mark.parametrize("status,pickup_by", [
    ("Held until 12/18/2026", date(2026, 12, 18)),
    ("Held", None),
    ("Pick up by 1/5/2027", date(2027, 1, 5)),
    ("Held (through 1/9/2027)", date(2027, 1, 9)),
    ("Held thru 1/9/2027", date(2027, 1, 9)),
])
def test_ready_hold_pickup_date_from_status_text(status, pickup_by):
    html = f"<table><tr><th>Title</th><th>Status</th></tr><tr><td><a href='x'>Book</a></td><td>{status}</td></tr></table>"
    (h,) = parsers.parse_holds(html)
    assert h.status is HoldStatus.READY and h.pickup_by == pickup_by


def test_hold_row_without_a_title_is_skipped():
    html = ("<table><tr><th>Title</th><th>Status</th></tr><tr><td></td><td>Held</td></tr>"
            "<tr><td>Real</td><td>Held</td></tr></table>")
    assert [h.title for h in parsers.parse_holds(html)] == ["Real"]


def test_upc_and_details_link_variants():
    cover = '<img src="https://secure.syndetics.com/index.aspx?upc=843501650813/sc.gif">'
    onclick = '<a href="#" onclick="showDetails(\'components/itemdetail.aspx?id=3\')">Item Details</a>'
    nothing = '<a href="javascript:void(0)">Item Details</a>'
    head = ("<table><tr><th>Title</th><th>Due date</th><th>Info</th></tr>")
    a, b = parsers.parse_checkouts(
        head + f"<tr><td>A {cover}</td><td>1/2/2027</td><td>{onclick}</td></tr>"
        f"<tr><td>B</td><td>1/2/2027</td><td>{nothing}</td></tr></table>")
    assert a.upc == "843501650813" and a.details_url == "components/itemdetail.aspx?id=3"
    assert b.details_url is None


# --------------------------------------------------------------------------- #
# Public title, copy and search pages
# --------------------------------------------------------------------------- #

def test_title_page_cleanup_and_garbage():
    html = ("<table><tr><td>Title:</td><td>Walden / Henry David Thoreau.</td></tr>"
            "<tr><td>Title:</td><td>ignored duplicate</td></tr>"
            "<tr><td>Author:</td><td>Thoreau, Henry David, author.</td></tr>"
            "<tr><td>ISBN:</td><td>9780375821813 9780375821813 0375821813</td></tr>"
            "<tr><td>Copies owned:</td><td>1,234</td></tr><tr><td>Current requests:</td><td>7</td></tr></table>")
    info = parsers.parse_title_page(html, "42")
    assert (info.bib_id, info.title, info.author) == ("42", "Walden", "Thoreau, Henry David")
    assert info.isbns == ["9780375821813", "0375821813"]            # duplicates collapsed
    assert (info.copies_owned, info.current_requests) == (1234, 7)
    with pytest.raises(PolarisParseError, match="title details"):
        parsers.parse_title_page("<html><body>nothing</body></html>", "1")


def test_copy_breakdown_edge_cases():
    with pytest.raises(PolarisParseError, match="Availability lookup failed"):
        parsers.parse_copies("POWERPAC-ERROR:SEARCH")
    html = ('<table><tr class="piece"><td class="piece">only one cell</td></tr>'
            '<tr class="piece"><td class="piecefront">J FIC</td><td class="piece"> </td><td class="piece"></td></tr>'
            '<tr class="piece"><td class="piecefront">J FIC</td><td class="piece"> </td><td class="piece">Out</td></tr></table>')
    c = parsers.parse_copies(html)
    assert (c.total, c.checked_out, c.other) == (2, 1, 1) and c.labels == {"Unknown": 1, "Out": 1}


def test_availability_edge_cases():
    html = ('<table><tr class="location"><td>Header only</td></tr>'
            '<tr class="location"><td><a>Main Library</a> (2 of 3 available)</td></tr></table>')
    assert [(b.name, b.available, b.total) for b in parsers.parse_availability(html)] == [("Main Library", 2, 3)]
    with pytest.raises(PolarisParseError):
        parsers.parse_availability("POWERPAC-ERROR:SEARCH")


def test_availability_fallback_for_unknown_markup():
    html = "<div>Main Library (2 of 3 available) - Park Branch (1 of 1 available)</div>"
    assert [(b.name, b.available, b.total) for b in parsers.parse_availability(html)] == [
        ("Main Library", 2, 3), ("Park Branch", 1, 1)]


def test_search_results_edge_cases():
    with pytest.raises(PolarisParseError, match="Search failed"):
        parsers.parse_search_results("POWERPAC-ERROR:SEARCH")
    html = ('<html><body><div><a href="/polaris/search/title.aspx?pos=1&cn=5">T</a>'
            '<span class="nsm-brief-label">Available copies:</span><span>3 (of 10)</span>'
            '<div><span class="nsm-brief-label">Orphan:</span></div></div>'
            '<a href="/polaris/search/browse.aspx?cn=9">not a title link</a></body></html>')
    (r,) = parsers.parse_search_results(html)
    assert (r.bib_id, r.title, r.copies_available, r.copies_owned, r.result_pos) == ("5", "T", 3, 10, "1")


def test_patron_detail_pages_edge_cases():
    for fn in (parsers.parse_item_details, parsers.parse_request_details):
        with pytest.raises(PolarisParseError):
            fn("<html><body>nothing here</body></html>")
    d = parsers.parse_item_details("<table><tr><td>Lonely</td></tr><tr><td>Title</td><td></td><td>X</td></tr></table>")
    assert d.title == "X" and d.renewals_permitted is None and d.renewal_blocked_reasons == []


# --------------------------------------------------------------------------- #
# Scrubber
# --------------------------------------------------------------------------- #

def test_scrub_removes_active_content_and_unknown_tags():
    html = ("<table><tr><th>Title</th><th>Due date</th></tr><tr>"
            "<td><font><a href='x'>Book</a></font><script>alert(1)</script>"
            "<select><option>a</option></select><!-- note --><img src='spacer.gif'>"
            "<input type='text' value='secret'></td><td><ul><li>1/2/2027</li></ul></td></tr></table>")
    out, report = scrub_page(html, "itemsout")
    for leak in ("alert", "secret", "<font", "<select", "<img", "note", "<script", "<ul"):
        assert leak not in out, leak
    assert "Book" in out and "1/2/2027" in out
    assert report.redactions["form_fields"] == 1 and report.rows_before == report.rows_after == 1


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #

def test_title_info_copy_totals():
    t = TitleInfo(bib_id="1")
    assert t.copies_listed is None and t.isbn is None
    t.branches = [BranchAvailability("a", 1, 2), BranchAvailability("b", 0, 3)]
    t.isbns = ["978", "123"]
    assert t.copies_listed == 5 and t.isbn == "978"


def test_account_helpers():
    old, future = date(2000, 1, 1), date(2999, 1, 1)
    acct = Account(
        checkouts=[Checkout(title="late", due_date=old), Checkout(title="fine", due_date=future),
                   Checkout(title="undated", due_date=None), Checkout(title="same", due_date=old)],
        holds=[Hold(title="a", status=HoldStatus.READY, status_text=""),
               Hold(title="b", status=HoldStatus.ACTIVE, status_text="")])
    assert [c.title for c in acct.overdue] == ["late", "same"]
    assert [h.title for h in acct.ready_for_pickup] == ["a"]
    assert acct.next_due.title == "late"                       # ties: first listed
    assert Account([], []).next_due is None
    undated = Checkout(title="x", due_date=None)
    assert undated.days_until_due() is None and undated.days_overdue() == 0 and not undated.is_overdue()


def test_copy_counts_helpers():
    c = CopyCounts(total=10, checked_out=6, on_order=2, in_processing=1, missing=1)
    assert c.circulating == 6
    assert c.summary() == "10 copies: 6 checked out, 2 on order, 1 in processing, 1 missing"
    assert describe_copies({"total": 1, "available": 1}) == "1 copy: 1 available"
    assert describe_copies({}) == "0 copies"


def test_scrub_cover_image_without_alt_text_keeps_only_the_isbn():
    html = ("<table><tr><th>Title</th><th>Due date</th></tr><tr><td><a href='x'>Book</a>"
            "<img src='https://secure.syndetics.com/index.aspx?isbn=9780000000002/sc.gif'></td>"
            "<td>1/2/2027</td></tr></table>")
    out, _ = scrub_page(html, "itemsout")
    assert 'src="cover.gif?isbn=9780000000002"' in out and "syndetics" not in out and "alt=" not in out


def test_title_and_author_split_without_a_cell():
    assert parsers._split_title_author(None, "Dune / Herbert, Frank") == ("Dune", "Herbert, Frank")
    assert parsers._split_title_author(None, "Plain") == ("Plain", None)


def test_title_page_with_an_empty_title_field():
    html = "<table><tr><td>Title:</td><td></td></tr><tr><td>Author:</td><td>Doe, Jane</td></tr></table>"
    info = parsers.parse_title_page(html, "5")
    assert info.title is None and info.author == "Doe, Jane"

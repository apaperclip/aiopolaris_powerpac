import re
from datetime import date
from pathlib import Path

import pytest

from aiopolaris_powerpac import HoldStatus, PolarisParseError
from aiopolaris_powerpac import parsers

FX = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FX / name).read_text()


def test_checkouts():
    items = parsers.parse_checkouts(load("itemsout_synthetic.html"))
    assert len(items) == 2
    a, b = items
    assert a.title == "Project Hail Mary" and a.author == "Weir, Andy"
    assert a.due_date == date(2025, 12, 20) and a.renewals_left == 2
    assert a.item_id == "111" and "syndetics" in a.cover_url
    assert b.author == "Herbert, Frank" and b.format == "DVD"
    assert b.is_overdue(today=date(2025, 12, 2))


def test_holds():
    holds = parsers.parse_holds(load("requests_synthetic.html"))
    assert [h.status for h in holds] == [HoldStatus.READY, HoldStatus.ACTIVE, HoldStatus.IN_TRANSIT]
    assert holds[0].pickup_by == date(2025, 12, 18)
    assert holds[0].pickup_location == "Main Library"
    assert (holds[1].queue_position, holds[1].queue_length) == (3, 12)


def test_empty_page():
    html = "<html><body><div id='ctl00_BodyMainContent'>You have no items out.</div></body></html>"
    assert parsers.parse_checkouts(html) == []


def test_garbage_raises():
    with pytest.raises(PolarisParseError):
        parsers.parse_holds("<html><body>Server error</body></html>")


def test_real_login_page():
    html = load("logon.html")
    assert parsers.is_login_page(html)
    assert "__VIEWSTATE" in parsers.hidden_form_fields(html)


@pytest.mark.parametrize("text,expected", [
    ("Held", HoldStatus.READY), ("Shipped", HoldStatus.IN_TRANSIT),
    ("Inactive", HoldStatus.INACTIVE), ("Unclaimed", HoldStatus.UNCLAIMED),
    ("Pending", HoldStatus.PENDING), ("Cancelled", HoldStatus.CANCELLED), ("???", HoldStatus.UNKNOWN),
])
def test_status_map(text, expected):
    assert parsers.parse_hold_status(text) is expected


@pytest.mark.parametrize("text,expected", [
    ("Requested", HoldStatus.ACTIVE),
    ("Active", HoldStatus.ACTIVE),
    ("Active (3 of 12)", HoldStatus.ACTIVE),
    ("Not Supplied", HoldStatus.NOT_SUPPLIED),
    ("Suspended", HoldStatus.INACTIVE),
    ("Held: 12/18/2025", HoldStatus.READY),
    ("Expired", HoldStatus.EXPIRED),
])
def test_status_labels(text, expected):
    assert parsers.parse_hold_status(text) is expected


def test_status_overrides():
    ov = {"Active": "pending"}
    assert parsers.parse_hold_status("Active", ov) is HoldStatus.PENDING
    assert parsers.parse_hold_status("active (1 of 2)", ov) is HoldStatus.PENDING
    assert parsers.parse_hold_status("Requested", ov) is HoldStatus.ACTIVE
    assert parsers.parse_hold_status("Inactive", ov) is HoldStatus.INACTIVE


def test_holds_with_overrides():
    html = load("requests_synthetic.html").replace("Active (3 of 12)", "Active")
    holds = parsers.parse_holds(html, {"Active": HoldStatus.PENDING})
    assert holds[1].status is HoldStatus.PENDING


@pytest.mark.parametrize("html", [
    "<html><body><div id='ctl00_BodyMainContent'>There are no fines. Hello.</div></body></html>",
    "<html><body><table><tr><th>Book Title</th><th>Weird</th></tr></table> You have no requests.</body></html>",
])
def test_unrelated_empty_text_is_not_empty(html):
    with pytest.raises(PolarisParseError):
        parsers.parse_holds(html)


@pytest.mark.parametrize("msg", ["You have no requests.", "There are no items out.",
                                 "You have no current holds", "No items checked out"])
def test_empty_messages(msg):
    html = f"<html><body><div id='ctl00_BodyMainContent'>{msg}</div></body></html>"
    assert parsers.parse_holds(html) == [] and parsers.parse_checkouts(html) == []


def test_real_polaris7_items_out():
    """Structure captured from a live PowerPAC 7 catalog (content anonymised)."""
    items = parsers.parse_checkouts(load("itemsout_polaris7.html"))
    assert len(items) == 7
    first = items[0]
    assert first.title == "Sample book one"
    assert first.due_date == date(2026, 11, 18)
    assert first.renewals_left == 0 and first.can_renew is False
    assert first.call_number == "J FICTION AAA"
    assert first.owning_library == "Branch A"
    assert first.author is None and first.format is None
    assert items[3].title == "Sample book four : a subtitle with more words"
    renewable = [i.title for i in items if i.can_renew]
    assert renewable == ["Sample book three", "Sample six", "Sample book seven! : 300 facts"]
    assert all(i.renewals_left == 10 for i in items if i.can_renew)
    assert all(i.renewals_left == 0 for i in items if not i.can_renew)
    assert sum(i.is_overdue(today=date(2026, 12, 11)) for i in items) == 2


def test_days_overdue():
    from aiopolaris_powerpac import Checkout
    c = Checkout(title="x", due_date=date(2026, 11, 18))
    assert c.days_overdue(today=date(2026, 12, 11)) == 23
    assert c.days_overdue(today=date(2026, 11, 18)) == 0
    assert Checkout(title="y", due_date=None).days_overdue() == 0


def test_identifiers():
    html = load("itemsout_synthetic.html").replace('href="#">Dune', 'href="../search/title.aspx?ctx=1&amp;cn=987654">Dune')
    a, b = parsers.parse_checkouts(html)
    assert a.isbn is None  # synthetic cover URL has no valid ISBN
    assert b.bib_id == "987654"


def test_title_page_public():
    info = parsers.parse_title_page(load("title_public.html"), "1521441")
    assert info.bib_id == "1521441"
    assert info.title.startswith("Charlotte's web")
    assert info.isbn and len(info.isbns) >= 1
    assert info.copies_owned == 19 and info.current_requests == 0
    assert info.branches is None and info.copies_available is None
    url = parsers.find_availability_url(load("title_public.html"))
    assert "ajaxavailability.aspx" in url and "bibid=1521441" in url and "&amp;" not in url


def test_availability_public():
    branches = parsers.parse_availability(load("availability_public.html"))
    assert [(b.name, b.available, b.total) for b in branches] == [
        ("Main Library", 2, 2), ("Park Branch", 1, 1), ("Riverside Library", 1, 1)]


def test_search_batch_public():
    results = {r.bib_id: r for r in parsers.parse_search_results(load("search_batch_public.html"))}
    assert set(results) == {"2605997", "1521441", "4272109", "1941165"}
    book = results["2605997"]
    assert (book.title, book.author, book.isbn, book.format) == (
        "Charlotte's web", "White, E. B. (Elwyn Brooks)", "9780060263850", "Book")
    assert (book.copies_available, book.copies_owned, book.current_requests) == (68, 142, 1)
    assert results["4272109"].author == "White, E. B. (Elwyn Brooks)"
    assert results["1521441"].author is None  # DVD, no author heading
    assert all(r.copies_available is not None and r.current_requests is not None
               for r in results.values())


def test_availability_error():
    with pytest.raises(PolarisParseError):
        parsers.parse_availability("POWERPAC-ERROR:SEARCH")


@pytest.mark.parametrize("raw,clean", [
    ("Shelley, Mary.", "Shelley, Mary"),
    ("White, Dana K. author.", "White, Dana K."),
    ("White, Dana K., author.", "White, Dana K."),
    ("Austen, Jane, 1775-1817", "Austen, Jane"),
    ("Twain, Mark, author", "Twain, Mark"),
    ("Dickens, Charles", "Dickens, Charles"),
    ("Smith, John, 1950- author.", "Smith, John"),
    ("White, E. B. (Elwyn Brooks), author. 1899-1985", "White, E. B. (Elwyn Brooks)"),
])
def test_clean_author(raw, clean):
    assert parsers.clean_author(raw) == clean


def test_search_results_system_availability_label():
    html = load("search_batch_public.html").replace("Available copies:", "System availability:")
    r = {x.bib_id: x for x in parsers.parse_search_results(html)}["2605997"]
    assert (r.copies_available, r.copies_owned) == (68, 142)


def test_item_details_real_structure():
    d = parsers.parse_item_details(load("itemdetails_polaris.html"))
    assert d.title == "Sample book one"
    assert d.author == "Author, Sample"
    assert d.format == "Book" and d.publisher is None
    assert d.item_barcode == "9000000001"
    assert d.call_number == "J FICTION AAA"
    assert d.owning_library == "Branch A" and d.loaning_branch == "Branch B"
    assert d.checkout_date == date(2026, 10, 28) and d.due_date == date(2026, 11, 18)
    assert d.requested_date is None
    assert d.renewals_permitted == 0
    assert d.renewal_blocked_reasons == ["The item has been reserved by another patron."]


def test_item_details_requested_date():
    html = load("itemdetails_polaris.html").replace(
        "<tr><td>Date of Checkout</td>", "<tr><td>Date Requested</td><td></td><td>10/1/2026</td></tr><tr><td>Date of Checkout</td>")
    assert parsers.parse_item_details(html).requested_date == date(2026, 10, 1)


def test_hold_requested_date_column():
    html = load("requests_synthetic.html").replace("<th>Pickup By</th>", "<th>Pickup By</th><th>Request Date</th>")
    html = html.replace("<td>12/18/2025</td></tr>", "<td>12/18/2025</td><td>11/1/2025</td></tr>")
    html = re.sub(r"(<td></td>)</tr>", r"\1<td></td></tr>", html)
    holds = parsers.parse_holds(html)
    assert holds[0].requested_date == date(2025, 11, 1)
    assert holds[0].pickup_by == date(2025, 12, 18)


def test_real_polaris_requests():
    found, waiting = parsers.parse_holds(load("requests_polaris.html"))
    assert found.title == "Sample request one" and found.author == "Author, Sample"
    assert found.status_text == "Active (as of 12/11/2026)"
    assert found.status is HoldStatus.ACTIVE            # "Active" = item found here; see override test
    assert found.status_date == date(2026, 12, 11)
    assert (found.queue_position, found.queue_length) == (1, 1)
    assert found.pickup_location == "Branch B"
    assert found.bib_id == "11111" and found.isbn == "9780000000002"
    assert found.hold_id == "50000001" and found.pickup_by is None

    # waiting list: "Requested (since ...)", position 56 of 56
    assert waiting.title == "Sample request two"
    assert waiting.author == "Writer, Another"           # ", author." cleaned
    assert waiting.status_text == "Requested (since 12/11/2026)"
    assert waiting.status is HoldStatus.ACTIVE
    assert waiting.status_date == date(2026, 12, 11)     # "since" as well as "as of"
    assert (waiting.queue_position, waiting.queue_length) == (56, 56)
    assert waiting.bib_id == "22222" and waiting.hold_id == "50000002"


def test_real_polaris_requests_override():
    found, waiting = parsers.parse_holds(load("requests_polaris.html"), {"Active": "pending"})
    assert found.status is HoldStatus.PENDING             # copy found
    assert waiting.status is HoldStatus.ACTIVE            # "Requested" unaffected: still waiting


def test_request_details_real_structure():
    d = parsers.parse_request_details(load("requestdetails_polaris.html"), {"Active": "pending"})
    assert d.title == "Sample request one" and d.author == "Author, Sample"
    assert d.isbn == "9780000000002" and d.format == "Book"
    assert d.series == "Sample series ; 4"
    assert d.status_text == "Active [12/11/2026]"
    assert d.status is HoldStatus.PENDING and d.status_date == date(2026, 12, 11)
    assert d.placed_date == date(2026, 12, 11)
    assert d.activation_date == date(2026, 12, 11)
    assert d.expiration_date == date(2029, 9, 5)
    assert d.pickup_location == "Branch B"
    assert d.process == "First available copy."
    assert parsers.parse_request_details(load("requestdetails_polaris.html")).status is HoldStatus.ACTIVE


def test_paginated_lists_are_refused():
    html = load("itemsout_polaris7.html").replace("</table>", "</table><div>Page 1 of 2</div>")
    with pytest.raises(PolarisParseError, match="2 pages"):
        parsers.parse_checkouts(html)
    one = load("itemsout_polaris7.html").replace("</table>", "</table><div>Page 1 of 1</div>")
    assert len(parsers.parse_checkouts(one)) == 7


def test_item_id_from_details_link():
    """Real link shape: patronaccount/components/ajaxiteminfo.aspx?RecID=N&VendorObjID=&VendorID=N"""
    link = ('<a href="https://catalog.example.org/polaris/patronaccount/components/'
            'ajaxiteminfo.aspx?RecID=1234567&amp;VendorObjID=&amp;VendorID=1">Item Details</a>')
    html = load("itemsout_polaris7.html").replace(
        '<a href="#">\n<i></i>\n\n                                        Item Details', link, 1)
    first = parsers.parse_checkouts(html)[0]
    assert first.item_id == "1234567"
    assert first.details_url.endswith("ajaxiteminfo.aspx?RecID=1234567&VendorObjID=&VendorID=1")


def test_hold_id_from_request_link():
    """Real link shape: patronaccount/components/ajaxrequestdetails.aspx?ReqID=N&ReqTypID=N"""
    link = ('<a href="https://catalog.example.org/polaris/patronaccount/components/'
            'ajaxrequestdetails.aspx?ReqID=50000999&amp;ReqTypID=2">')
    html = load("requests_polaris.html").replace('<a href="#">\n<i></i>', link + "\n<i></i>", 1)
    h = parsers.parse_holds(html)[0]
    assert h.hold_id == "50000999"                       # from ReqID, preferred over link text
    assert h.details_url.endswith("ajaxrequestdetails.aspx?ReqID=50000999&ReqTypID=2")
    plain = parsers.parse_holds(load("requests_polaris.html"))[0]
    assert plain.hold_id == "50000001"                   # fallback: digits in link text


def test_copy_breakdown():
    rows = "".join(
        f'<tr class="piece"><td class="piecefront">J FIC X</td><td class="piece"> </td>'
        f'<td class="piece"> {label}</td><td class="piece">Book</td></tr>'
        for label in ["Out"] * 4 + ["In", "Held", "Transferred", "On-Order", "In-Processing",
                                    "Missing", "Checked out", "Weird status"])
    c = parsers.parse_copies(f"<table class='availability__table'>{rows}</table>")
    assert c.total == 12 and c.checked_out == 5 and c.available == 1
    assert (c.held, c.in_transit, c.on_order, c.in_processing, c.missing, c.other) == (1, 1, 1, 1, 1, 1)
    assert c.circulating == 9
    assert c.labels["Out"] == 4 and c.labels["On-Order"] == 1
    assert c.as_dict()["checked_out"] == 5 and c.as_dict()["total"] == 12


def test_copy_breakdown_real_availability_page():
    c = parsers.parse_copies(load("availability_public.html"))
    assert c.total == 4 and c.available == 4                # 3 branches: 2 + 1 + 1, all "In"


@pytest.mark.parametrize("label,status", [
    ("In", "available"), ("Out", "checked_out"), ("Checked Out", "checked_out"),
    ("Held", "held"), ("Transferred", "in_transit"), ("In-Transit", "in_transit"),
    ("On-Order", "on_order"), ("On Order", "on_order"), ("In-Processing", "in_processing"),
    ("Shelving Cart", "available"), ("Lost", "missing"), ("Claim Returned", "missing"), ("Withdrawn", "missing"), ("Bindery", "other"),
])
def test_copy_status_labels(label, status):
    assert parsers.copy_status(label).value == status

import pytest
from pathlib import Path

from aiopolaris_powerpac import parsers
from aiopolaris_powerpac.scrub import scrub_page

FX = Path(__file__).parent / "fixtures"
CARD = "21234000123456"

DIRTY = f"""<html><head><script>var patronID=998877; var bc='{CARD}';</script></head><body>
<form id="formMain"><input type="hidden" name="__VIEWSTATE" value="SECRETSTATE"/>
<div class="header">Welcome, Jane Q. Doe! jane.doe@example.com (614) 555-0199
 123 N High Street, Springfield</div>
<div id="ctl00_BodyMainContent">
<table class="patrongrid" id="grid" onclick="sel(998877)">
<tr><th><input type="checkbox"/></th><th></th><th>Title</th><th>Format</th><th>Renewals Left</th><th>Due Date</th></tr>
<tr><td><input type="checkbox" name="chk" value="111" onclick="x('{CARD}')"/></td>
<td><img src="https://secure.syndetics.com/index.aspx?isbn=9780593135204/sc.gif" alt="cover"/></td>
<td><a href="/polaris/search/title.aspx?pos=1&amp;cn=4455667&amp;patron=998877">Project Hail Mary</a> by Weir, Andy
 <span data-patronid="998877">note for Jane Doe: call 614.555.0199</span></td>
<td>Book</td><td>2</td><td>12/20/2025</td></tr>
<tr><td><input type="checkbox" value="222"/></td><td></td>
<td><a href="#">Dune</a> / Herbert, Frank</td><td>DVD</td><td>0</td><td>12/1/25</td></tr>
</table></div>
<div class="account-summary">Card {CARD} expires 1/1/2027. Address: 123 N High Street</div>
</form></body></html>"""


def test_scrub_removes_personal_data():
    out, report = scrub_page(DIRTY, "itemsout", [CARD, "Jane", "Doe"])
    assert out is not None
    for leak in (CARD, "Jane", "Doe", "jane.doe", "555-0199", "555.0199", "High Street",
                 "998877", "SECRETSTATE", "Welcome", "<script", "onclick",
                 "patrongrid", "expires"):
        assert leak not in out, leak
    assert report.rows_before == report.rows_after == 2
    assert report.redactions["PHONE"] == 1 and report.redactions["REDACTED"] >= 2


def test_scrubbed_output_still_parses_identically():
    out, _ = scrub_page(DIRTY, "itemsout", [CARD])
    a, b = parsers.parse_checkouts(DIRTY), parsers.parse_checkouts(out)
    strip = lambda items: [(i.title, i.due_date, i.renewals_left, i.format, i.item_id) for i in items]
    assert strip(a) == strip(b)
    assert b[0].author.startswith("Weir, Andy") and "614" not in b[0].author
    assert b[0].bib_id == "4455667" and b[0].isbn == "9780593135204"
    assert "patron" not in out


def test_requests_fixture_roundtrip():
    html = (FX / "requests_synthetic.html").read_text()
    out, report = scrub_page(html, "requests")
    assert report.rows_after == 3
    assert [h.status for h in parsers.parse_holds(out)] == [h.status for h in parsers.parse_holds(html)]


def test_no_table_writes_nothing():
    out, report = scrub_page("<html><body>Hello Jane Doe, you have no items out.</body></html>", "itemsout")
    assert out is None and not report.found_table
    assert "Nothing written" in report.summary()


def test_details_link_and_fragment_scrub():
    row = ('<table><tr><th>Title</th><th>Due date</th><th>x</th></tr><tr><td><a href="#">Book</a></td>'
           '<td>1/2/2026</td><td><a href="javascript:showModal(\'components/itemdetail.aspx?id=123&p=9\')">'
           'Item Details</a></td></tr></table>')
    (item,) = parsers.parse_checkouts(row)
    assert item.details_url == "components/itemdetail.aspx?id=123&p=9"
    from aiopolaris_powerpac.scrub import link_shape, scrub_fragment
    assert link_shape(item.details_url) == "components/itemdetail.aspx?id=N&p=N"
    page = (f"<html><body><nav>Welcome Jane Doe</nav><div id='ctl00_BodyMainContent'>"
            f"<script>x={CARD}</script><dl class='a'><dt>Checked out</dt><dd>11/4/2026</dd>"
            f"<dt>Patron</dt><dd>Jane Doe, jane@x.org, {CARD}</dd></dl></div></body></html>")
    out, counts = scrub_fragment(page, [CARD, "Jane", "Doe"])
    assert "11/4/2026" in out and "Checked out" in out
    for leak in ("Jane", "Doe", "jane@", CARD, "class=", "<script"):
        assert leak not in out


def test_item_barcode_is_kept_but_card_is_not():
    from aiopolaris_powerpac.scrub import scrub_fragment
    page = (f"<div id='ctl00_BodyMainContent'>"
            f"<dl><dt>Item Barcode</dt><dd>31234005556667</dd>"
            f"<dt>Other</dt><dd>98765432101234</dd></dl>"
            f"<p>Item Barcode: 31234008889990</p>"
            f"<dl><dt>Item Barcode</dt><dd>{CARD}</dd></dl></div>")
    out, counts = scrub_fragment(page, [CARD])
    assert "31234005556667" in out and "31234008889990" in out
    assert "98765432101234" not in out and CARD not in out
    assert counts["NUMBER"] == 1 and counts["REDACTED"] == 1


def test_item_barcode_column_kept_in_tables():
    html = ("<table><tr><th>Title</th><th>Due date</th><th>Item barcode</th><th>Note</th></tr>"
            "<tr><td><a href='#'>Book</a></td><td>1/2/2026</td><td>31234005556667</td>"
            "<td>98765432101234</td></tr></table>")
    out, _ = scrub_page(html, "itemsout")
    assert "31234005556667" in out and "98765432101234" not in out


@pytest.mark.parametrize("label", ["ISBN/ISSN", "ISBN", "UPC", "Control Number"])
def test_book_identifiers_kept(label):
    from aiopolaris_powerpac.scrub import scrub_fragment
    page = (f"<div id='ctl00_BodyMainContent'><table><tr><td>{label}</td><td></td>"
            f"<td>9780448089041 9780448189048</td></tr>"
            f"<tr><td>Phone</td><td></td><td>6145550199123</td></tr></table></div>")
    out, counts = scrub_fragment(page, [CARD])
    assert "9780448089041" in out and "9780448189048" in out
    assert "6145550199123" not in out and counts["NUMBER"] == 1

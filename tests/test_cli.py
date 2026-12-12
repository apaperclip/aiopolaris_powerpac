"""The aiopolaris-powerpac command line tool, against the fake catalog."""

import builtins
import getpass
from datetime import date

import pytest
from fake_catalog import CTX, GOOD, FakeCatalog

from aiopolaris_powerpac import __main__ as cli
from aiopolaris_powerpac import models


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    """Overdue maths uses date.today(); pin it so tests don't depend on the real date."""
    class Frozen(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 11)

    monkeypatch.setattr(models, "date", Frozen)


async def run(argv, url, creds=GOOD):
    args = cli.build_parser().parse_args(argv)
    return await cli._run(args, url, *creds)


async def test_default_listing(catalog, capsys):
    _, url, _ = catalog
    assert await run([], url) == 0
    out = capsys.readouterr().out
    assert "Checked out (7):" in out and "Holds (2):" in out
    assert "OVERDUE 23d" in out and "OVERDUE 11d" in out       # 2026-11-18 / 11-30 vs frozen 12-11
    assert "renewable" in out and "not renewable" in out
    assert "[cn=2605997]" in out
    assert "position 56 of 56" in out and "since 2026-12-11" in out
    assert "Item details" not in out and "Title details" not in out


async def test_status_override_changes_hold_state(catalog, capsys):
    _, url, _ = catalog
    await run([], url)
    assert "[active position 1 of 1] (Active (as of 12/11/2026))" in capsys.readouterr().out
    await run(["--status", "Active=pending"], url)
    assert "[pending position 1 of 1]" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["Active=bogus", "Active"])
async def test_bad_status_option_is_reported(catalog, capsys, flag):
    _, url, _ = catalog
    assert await run(["--status", flag], url) == 2
    assert capsys.readouterr().out.startswith("error:")


async def test_bad_url_is_reported(capsys):
    assert await run([], "examplelibrary") == 2
    assert "no domain ending" in capsys.readouterr().out


async def test_bad_credentials_exit_code_and_message(catalog, capsys):
    fake, url, _ = catalog
    assert await run([], url, ("1234", "9999")) == 1
    assert "PolarisAuthError" in capsys.readouterr().out and fake.login_attempts == 1


async def test_item_details_and_titles(catalog, capsys):
    _, url, _ = catalog
    assert await run(["--item-details", "--titles"], url) == 0
    out = capsys.readouterr().out
    assert "Item details (1 request per item):" in out
    assert "out 2026-10-28" in out and "blocked: The item has been reserved by another patron." in out
    assert "placed 2026-12-11" in out and "process: First available copy." in out
    assert "Title details (public catalog):" in out and "White, E. B." in out


async def test_item_details_errors_are_listed_not_fatal(catalog, capsys):
    fake, url, _ = catalog
    fake.fail["ajaxiteminfo"] = 500
    fake.fail["ajaxrequestdetails"] = 500
    fake.fail["ajaxResults"] = 500
    assert await run(["--item-details", "--titles"], url) == 0
    out = capsys.readouterr().out
    assert "Sample book one: HTTP 500" in out and "details: HTTP 500" in out
    assert "  error: HTTP 500" in out


async def test_missing_details_link_is_reported(catalog_factory, capsys):
    import re
    fake, url, _ = await catalog_factory()
    fake.items_out = re.sub(r'<a href="[^"]*ajaxiteminfo[^>]*>.*?</a>', "", fake.items_out, flags=re.S)
    assert await run(["--item-details"], url) == 0
    assert capsys.readouterr().out.count("no Item Details link") == 7


async def test_dump_writes_scrubbed_files(aiohttp_server, tmp_path, capsys):
    card, pin = "29999000111222", "73914"
    fake = FakeCatalog(good=(card, pin))
    server = await aiohttp_server(fake.app())
    url = f"{server.make_url('/polaris/default.aspx')}?ctx={CTX}"
    out_dir = tmp_path / "dump"
    assert await run(["--dump", str(out_dir), "--redact", "Sample"], url, (card, pin)) == 0
    out = capsys.readouterr().out
    assert "item details link shape: " in out and "ajaxiteminfo.aspx?RecID=N" in out
    assert "request info link shape: " in out and "ReqID=N&ReqTypID=N" in out
    assert "Open the files and read them before sharing." in out
    names = sorted(p.name for p in out_dir.iterdir())
    assert names == ["itemdetails.html", "itemsout.html", "requestdetails.html", "requests.html"]
    for p in out_dir.iterdir():
        text = p.read_text()
        assert card not in text and pin not in text and "Sample" not in text and "<script" not in text


async def test_dump_item_selects_which_details_page(catalog, tmp_path, capsys):
    fake, url, _ = catalog
    assert await run(["--dump", str(tmp_path), "--dump-item", "book three"], url) == 0
    assert (tmp_path / "itemdetails.html").exists()
    assert any("RecID=1000003" in h for h in fake.hits)          # the third row, not the first
    assert not any("RecID=1000001" in h for h in fake.hits)
    capsys.readouterr()
    assert await run(["--dump", str(tmp_path), "--dump-item", "nonexistent"], url) == 0
    out = capsys.readouterr().out
    assert "no checkout title contains 'nonexistent'" in out and "item details link shape: NOT FOUND" in out


async def test_dump_with_empty_account_writes_nothing(catalog_factory, tmp_path, capsys):
    page = "<html><body><div id='ctl00_BodyMainContent'>You have no {} .</div></body></html>"
    fake, url, _ = await catalog_factory(items_out=page.format("items out"),
                                         requests=page.format("requests"))
    assert await run(["--dump", str(tmp_path)], url) == 0
    out = capsys.readouterr().out
    assert out.count("no data table recognised") == 2 and out.count("NOT FOUND") == 2
    assert list(tmp_path.iterdir()) == []


async def test_empty_account_listing(catalog_factory, capsys):
    page = "<html><body><div id='ctl00_BodyMainContent'>You have no {} .</div></body></html>"
    _, url, _ = await catalog_factory(items_out=page.format("items out"), requests=page.format("requests"))
    assert await run([], url) == 0
    out = capsys.readouterr().out
    assert "Checked out (0):" in out and "Holds (0):" in out


# --------------------------------------------------------------------------- #
# main(): argument and credential plumbing
# --------------------------------------------------------------------------- #

def test_main_reads_credentials_from_environment(monkeypatch):
    seen = {}

    async def fake_run(args, url, barcode, pin):
        seen.update(url=url, barcode=barcode, pin=pin, titles=args.titles)
        return 0

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setenv("POLARIS_URL", "catalog.example.org/polaris")
    monkeypatch.setenv("POLARIS_BARCODE", "card")
    monkeypatch.setenv("POLARIS_PIN", "pin")
    with pytest.raises(SystemExit) as exit_:
        cli.main(["--titles"])
    assert exit_.value.code == 0
    assert seen == {"url": "catalog.example.org/polaris", "barcode": "card", "pin": "pin", "titles": True}


def test_main_prompts_when_nothing_is_provided(monkeypatch):
    seen = {}

    async def fake_run(args, url, barcode, pin):
        seen.update(url=url, barcode=barcode, pin=pin)
        return 3

    monkeypatch.setattr(cli, "_run", fake_run)
    for var in ("POLARIS_URL", "POLARIS_BARCODE", "POLARIS_PIN"):
        monkeypatch.delenv(var, raising=False)
    answers = iter(["https://catalog.example.org/polaris", "typed-card"])
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(answers))
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="": "typed-pin")
    with pytest.raises(SystemExit) as exit_:
        cli.main(["-v"])
    assert exit_.value.code == 3
    assert seen == {"url": "https://catalog.example.org/polaris", "barcode": "typed-card",
                    "pin": "typed-pin"}


def test_url_argument_beats_environment(monkeypatch):
    seen = {}

    async def fake_run(args, url, barcode, pin):
        seen["url"] = url
        return 0

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setenv("POLARIS_URL", "from-env.example.org")
    monkeypatch.setenv("POLARIS_BARCODE", "c")
    monkeypatch.setenv("POLARIS_PIN", "p")
    with pytest.raises(SystemExit):
        cli.main(["from-arg.example.org"])
    assert seen["url"] == "from-arg.example.org"


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["--version"])
    assert exit_.value.code == 0 and capsys.readouterr().out.startswith("aiopolaris-powerpac ")

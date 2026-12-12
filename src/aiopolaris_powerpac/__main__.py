"""CLI for testing:  python -m aiopolaris_powerpac [--dump DIR]

Catalog URL, card number and PIN come from args / POLARIS_URL,
POLARIS_BARCODE, POLARIS_PIN env vars, or are prompted for.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
from datetime import date
from importlib.metadata import version
from pathlib import Path
from typing import Any

from .client import PolarisClient
from .exceptions import PolarisError
from .scrub import link_shape, scrub_fragment, scrub_page

_PAGES = {
    "itemsout": "patronaccount/itemsout.aspx",
    "requests": "patronaccount/requests.aspx",
}


async def _run(args: argparse.Namespace, url: str, barcode: str, pin: str) -> int:
    try:
        overrides = dict(kv.split("=", 1) for kv in args.status)
        client = PolarisClient(url, barcode, pin, ctx=args.ctx, status_overrides=overrides)
    except ValueError as err:
        print(f"error: {err}")
        return 2
    async with client as c:
        try:
            if args.dump:
                out = Path(args.dump)
                out.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - CLI only, tiny local files
                terms = [barcode, *args.redact]
                for name, path in _PAGES.items():
                    html, report = scrub_page(await c.fetch_raw(path), name, terms)
                    print(report.summary())
                    if html is not None:
                        f = out / f"{name}.html"
                        f.write_text(html)
                        print(f"  wrote {f}")
                items = await c.get_checkouts()
                pick = [i for i in items if i.details_url and
                        (not args.dump_item or args.dump_item.lower() in i.title.lower())]
                details_link = pick[0].details_url if pick else None
                if args.dump_item and not pick:
                    print(f"no checkout title contains {args.dump_item!r}")
                print(f"item details link shape: {link_shape(details_link) or 'NOT FOUND'}")
                if details_link:
                    html, counts = scrub_fragment(await c.fetch_details_page(details_link), terms)
                    f = out / "itemdetails.html"
                    f.write_text(html)
                    red = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()) if v) or "none"
                    print(f"  wrote {f} (redacted: {red})")
                holds = await c.get_holds()
                hpick = [h for h in holds if h.details_url and
                         (not args.dump_item or args.dump_item.lower() in h.title.lower())]
                hdetails = hpick[0].details_url if hpick else None
                print(f"request info link shape: {link_shape(hdetails) or 'NOT FOUND'}")
                if hdetails:
                    html, counts = scrub_fragment(await c.fetch_details_page(hdetails), terms)
                    f = out / "requestdetails.html"
                    f.write_text(html)
                    red = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()) if v) or "none"
                    print(f"  wrote {f} (redacted: {red})")
                print("\nOpen the files and read them before sharing.")
                return 0
            acct = await c.get_account()
            details: dict[int, Any] = {}
            if args.item_details:
                for co in acct.checkouts:
                    try:
                        details[id(co)] = await c.get_item_details(co)
                    except PolarisError as err:
                        details[id(co)] = err
                for h in acct.holds:
                    try:
                        details[id(h)] = await c.get_request_details(h)
                    except PolarisError as err:
                        details[id(h)] = err
        except PolarisError as err:
            print(f"error: {type(err).__name__}: {err}")
            return 1

    print(f"Checked out ({len(acct.checkouts)}):")
    for co in sorted(acct.checkouts, key=lambda x: x.due_date or date.max):
        flag = f"  OVERDUE {co.days_overdue()}d" if co.is_overdue() else ""
        ids = " ".join(f"{k}={v}" for k, v in (("cn", co.bib_id), ("isbn", co.isbn), ("upc", co.upc)) if v)
        flag += f"  [{ids}]" if ids else ""
        renew = "renewable" if co.can_renew else ("not renewable" if co.can_renew is False else "")
        print(f"  due {co.due_date}  renewals={co.renewals_left} {renew}  {co.title}"
              f"{' — ' + co.author if co.author else ''}{flag}")
    if args.item_details:
        print("\nItem details (1 request per item):")
        for co in acct.checkouts:
            d = details.get(id(co))
            if isinstance(d, PolarisError):
                print(f"  {co.title}: {d}")
            elif d is None:
                print(f"  {co.title}: no Item Details link")
            else:
                why = f"  blocked: {'; '.join(d.renewal_blocked_reasons)}" if d.renewal_blocked_reasons else ""
                print(f"  {co.title[:40]}: out {d.checkout_date}  requested {d.requested_date}  "
                      f"loaned by {d.loaning_branch}  owned by {d.owning_library}{why}")
    if args.titles:
        print("\nTitle details (public catalog):")
        async with PolarisClient(url, "", "") as pub:
            try:
                titles = await pub.get_titles([*(x.bib_id for x in acct.checkouts), *(h.bib_id for h in acct.holds)])
            except PolarisError as err:
                titles = {}
                print(f"  error: {err}")
            for i in titles.values():
                print(f"  {i.title} / {i.author}  isbn={i.isbn}  owned={i.copies_owned} "
                      f"available={i.copies_available} requests={i.current_requests}")
    print(f"\nHolds ({len(acct.holds)}):")
    for h in acct.holds:
        pos = f" position {h.queue_position} of {h.queue_length}" if h.queue_position else ""
        by = f" pick up by {h.pickup_by}" if h.pickup_by else ""
        since = f" since {h.status_date}" if h.status_date else ""
        print(f"  [{h.status.value}{pos}] ({h.status_text}) {h.title}  @ {h.pickup_location}{by}{since}"
              f"  [cn={h.bib_id} request={h.hold_id}]")
        d = details.get(id(h))
        if isinstance(d, PolarisError):
            print(f"      details: {d}")
        elif d is not None:
            print(f"      placed {d.placed_date}  active from {d.activation_date}  "
                  f"expires {d.expiration_date}  process: {d.process}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aiopolaris-powerpac")
    p.add_argument("url", nargs="?", help="any URL from the library's PowerPAC catalog")
    p.add_argument("--ctx", help="override org context (e.g. 3.1033.0.0.1)")
    p.add_argument("--dump", metavar="DIR",
                   help="save scrubbed checkouts/holds tables as test fixtures")
    p.add_argument("--dump-item", metavar="TITLE",
                   help="with --dump: which checkout's Item Details to save (title substring)")
    p.add_argument("--redact", metavar="TEXT", action="append", default=[],
                   help="extra text to redact from dumps, e.g. your name (repeatable)")
    p.add_argument("--status", metavar="LABEL=STATE", action="append", default=[],
                   help="map a hold-status label, e.g. --status Active=pending (repeatable)")
    p.add_argument("--item-details", action="store_true",
                   help="also fetch Item Details per checkout and request details per hold (1 request each)")
    p.add_argument("--titles", action="store_true",
                   help="also look up author, ISBN, copies available and requests per title")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {version('aiopolaris-powerpac')}")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    url = args.url or os.environ.get("POLARIS_URL") or input("Catalog URL: ")
    barcode = os.environ.get("POLARIS_BARCODE") or input("Library card number: ")
    pin = os.environ.get("POLARIS_PIN") or getpass.getpass("PIN: ")
    raise SystemExit(asyncio.run(_run(args, url, barcode, pin)))


if __name__ == "__main__":
    main()

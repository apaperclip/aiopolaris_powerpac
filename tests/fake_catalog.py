"""A fake Polaris PowerPAC site for end-to-end tests.

Serves the anonymised pages in ``tests/fixtures`` with realistic links, keeps
server-side sessions (that tests can expire), records every request, and can
inject failures. Behaviour mirrored from the real catalog:

* logon form with ViewState; a rejected login re-renders the form with an error
* logged-out requests to account pages redirect to ``logon.aspx``
* Item Details / request information pages are AJAX fragments (need a session)
* ``ajaxResults.aspx`` and ``ajaxavailability.aspx`` only work after a search
  or title page was opened in the same session (else ``POWERPAC-ERROR:SEARCH``)
* the title page embeds an absolute availability URL
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

FX = Path(__file__).parent / "fixtures"
GOOD = ("1234", "0000")
CTX = "7.1033.0.0.1"
# cn values that exist in search_batch_public.html
LOAN_CNS = ["2605997", "1521441", "900003", "900004", "900005", "900006", "900007"]
HOLD_CNS = {"11111": "4272109", "22222": "1941165"}


LINK_STYLES = {
    # how the account pages link to the AJAX details fragments
    "relative": "components/",                                   # relative to patronaccount/
    "rooted": "/polaris/patronaccount/components/",
    "absolute": "__ORIGIN__/polaris/patronaccount/components/",  # what the real catalog does
}


def _items_out_page(style: str = "absolute") -> str:
    html = (FX / "itemsout_polaris7.html").read_text()
    n = iter(range(7))
    html = re.sub(r'<a href="#">(Sample book[^<]*|Sample six)</a>',
                  lambda m: f'<a href="title.aspx?cn={LOAN_CNS[next(n)]}">{m.group(1)}</a>', html)
    rec = iter(range(1000001, 1000100))
    return re.sub(
        r'<a href="#">\s*<i></i>\s*Item Details\s*</a>',
        lambda _: (f'<a href="{LINK_STYLES[style]}ajaxiteminfo.aspx?'
                   f'RecID={next(rec)}&amp;VendorObjID=&amp;VendorID=1"><i></i> Item Details</a>'),
        html)


def _requests_page(style: str = "absolute") -> str:
    html = (FX / "requests_polaris.html").read_text()
    for old, new in HOLD_CNS.items():
        html = html.replace(f"cn={old}", f"cn={new}")
    return re.sub(
        r'<a href="#">\s*<i></i>\s*Information link for this title (\d+)\s*</a>',
        lambda m: (f'<a href="{LINK_STYLES[style]}ajaxrequestdetails.aspx?'
                   f'ReqID={m.group(1)}&amp;ReqTypID=2"><i></i> Information link for this title {m.group(1)}</a>'),
        html)


@dataclass
class FakeCatalog:
    link_style: str = "absolute"
    items_out: str = ""
    requests: str = ""
    logins: int = 0                      # successful logins
    login_attempts: int = 0              # every logon POST (lockout safety)
    logouts: int = 0
    hits: list[str] = field(default_factory=list)
    sessions: set[str] = field(default_factory=set)
    fail: dict[str, int] = field(default_factory=dict)   # path fragment -> HTTP status
    good: tuple[str, str] = GOOD
    sessions_invalid: bool = False        # login succeeds, but account pages never honour the session
    slow: dict[str, float] = field(default_factory=dict)  # path fragment -> delay (s)

    def __post_init__(self) -> None:
        self.items_out = self.items_out or _items_out_page(self.link_style)
        self.requests = self.requests or _requests_page(self.link_style)

    def expire_sessions(self) -> None:
        self.sessions.clear()

    def count(self, fragment: str) -> int:
        return sum(fragment in h for h in self.hits)

    # -- app ------------------------------------------------------------- #

    def app(self) -> web.Application:
        logon = (FX / "logon.html").read_text()

        @web.middleware
        async def record(request: web.Request, handler):  # type: ignore[no-untyped-def]
            self.hits.append(request.path_qs)
            for frag, delay in self.slow.items():
                if frag in request.path_qs:
                    await asyncio.sleep(delay)
            for frag, status in self.fail.items():
                if frag in request.path_qs:
                    return web.Response(status=status, text="error")
            return await handler(request)

        def authed(request: web.Request) -> bool:
            return not self.sessions_invalid and request.cookies.get("auth") in self.sessions

        def need_auth(request: web.Request) -> None:
            if not authed(request):
                raise web.HTTPFound("/polaris/logon.aspx")

        def html(text: str) -> web.Response:
            return web.Response(text=text, content_type="text/html")

        async def home(_: web.Request) -> web.Response:
            return html('<html><body><a href="/about">About</a>'
                        f'<a href="/polaris/default.aspx?ctx={CTX}">Search the catalog</a></body></html>')

        async def logon_get(request: web.Request) -> web.Response:
            if request.query.get("logoff") == "1":
                self.sessions.discard(request.cookies.get("auth", ""))
                self.logouts += 1
            return html(logon)

        async def logon_post(request: web.Request) -> web.Response:
            self.login_attempts += 1
            form = await request.post()
            assert form.get("__VIEWSTATE"), "ViewState must be posted back"
            if (form["ctl00$BodyMainContent$textboxBarcodeUsername"],
                    form["ctl00$BodyMainContent$textboxPassword"]) != self.good:
                return html(logon.replace(
                    "<form", '<div class="message-panel">Card number or PIN is incorrect. '
                    f'Login attempt {self.login_attempts} of 5.</div><form'))
            self.logins += 1
            token = f"session{self.logins}"
            self.sessions.add(token)
            resp = web.HTTPFound("/polaris/patronaccount/default.aspx")
            resp.set_cookie("auth", token)
            raise resp

        def account_page(attr: str):  # type: ignore[no-untyped-def]
            async def handler(request: web.Request) -> web.Response:
                need_auth(request)
                return html(getattr(self, attr).replace("__ORIGIN__", str(request.url.origin())))
            return handler

        def fragment(name: str):  # type: ignore[no-untyped-def]
            async def handler(request: web.Request) -> web.Response:
                need_auth(request)
                return html((FX / name).read_text())
            return handler

        async def welcome(request: web.Request) -> web.Response:
            if request.cookies.get("auth") not in self.sessions:   # ignores sessions_invalid
                raise web.HTTPFound("/polaris/logon.aspx")
            return html("<html><body>Welcome</body></html>")

        async def default(_: web.Request) -> web.Response:
            return html("<html><body>Catalog home</body></html>")

        async def search(_: web.Request) -> web.Response:
            resp = html("<html><body>results</body></html>")
            resp.set_cookie("search", "1")
            return resp

        async def title(request: web.Request) -> web.Response:
            page = (FX / "title_public.html").read_text().replace(
                "https://catalog.example.org", str(request.url.origin()))
            resp = html(page)
            resp.set_cookie("search", "1")
            return resp

        def needs_search(name: str):  # type: ignore[no-untyped-def]
            async def handler(request: web.Request) -> web.Response:
                if request.cookies.get("search") != "1":
                    return web.Response(text="POWERPAC-ERROR:SEARCH")
                return html((FX / name).read_text())
            return handler

        app = web.Application(middlewares=[record])
        app.router.add_get("/", home)
        app.router.add_get("/polaris/default.aspx", default)
        app.router.add_get("/polaris/logon.aspx", logon_get)
        app.router.add_post("/polaris/logon.aspx", logon_post)
        app.router.add_get("/polaris/patronaccount/default.aspx", welcome)
        app.router.add_get("/polaris/patronaccount/itemsout.aspx", account_page("items_out"))
        app.router.add_get("/polaris/patronaccount/requests.aspx", account_page("requests"))
        app.router.add_get("/polaris/patronaccount/components/ajaxiteminfo.aspx",
                           fragment("itemdetails_polaris.html"))
        app.router.add_get("/polaris/patronaccount/components/ajaxrequestdetails.aspx",
                           fragment("requestdetails_polaris.html"))
        app.router.add_get("/polaris/search/searchresults.aspx", search)
        app.router.add_get("/polaris/search/title.aspx", title)
        app.router.add_get("/polaris/search/components/ajaxResults.aspx",
                           needs_search("search_batch_public.html"))
        app.router.add_get("/polaris/search/components/ajaxavailability.aspx",
                           needs_search("availability_public.html"))
        return app

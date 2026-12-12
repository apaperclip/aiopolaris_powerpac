"""Client tests against a fake PowerPAC served by aiohttp."""
from pathlib import Path

import pytest
from aiohttp import web

from aiopolaris_powerpac import PolarisAuthError, PolarisClient, normalize_catalog_url

FX = Path(__file__).parent / "fixtures"
LOGON = (FX / "logon.html").read_text()
GOOD = ("1234", "0000")


def make_app(state: dict) -> web.Application:
    async def logon_get(_):
        return web.Response(text=LOGON, content_type="text/html")

    async def logon_post(req):
        f = await req.post()
        assert f.get("__VIEWSTATE"), "ViewState must be posted back"
        if (f["ctl00$BodyMainContent$textboxBarcodeUsername"],
                f["ctl00$BodyMainContent$textboxPassword"]) != GOOD:
            bad = LOGON.replace("<form", '<div class="message-panel">PIN incorrect</div><form')
            return web.Response(text=bad, content_type="text/html")
        state["logins"] += 1
        resp = web.HTTPFound("/polaris/patronaccount/default.aspx")
        resp.set_cookie("auth", "1")
        raise resp

    def page(name):
        async def h(req):
            if req.cookies.get("auth") != "1":
                raise web.HTTPFound("/polaris/logon.aspx")
            return web.Response(text=(FX / name).read_text(), content_type="text/html")
        return h

    app = web.Application()
    app.router.add_get("/polaris/logon.aspx", logon_get)
    app.router.add_post("/polaris/logon.aspx", logon_post)
    app.router.add_get("/polaris/patronaccount/default.aspx", page("itemsout_synthetic.html"))
    app.router.add_get("/polaris/patronaccount/itemsout.aspx", page("itemsout_synthetic.html"))
    app.router.add_get("/polaris/patronaccount/requests.aspx", page("requests_synthetic.html"))
    app.router.add_get("/polaris/patronaccount/itemdetail.aspx", page("itemdetails_polaris.html"))
    return app


@pytest.fixture
async def server(aiohttp_server):
    state = {"logins": 0}
    srv = await aiohttp_server(make_app(state))
    return srv, state


async def test_bad_login(server):
    srv, _ = server
    async with PolarisClient(str(srv.make_url("/polaris")), "9", "9") as c:
        with pytest.raises(PolarisAuthError, match="incorrect"):
            await c.get_checkouts()


async def test_full_flow_and_relogin(server):
    srv, state = server
    async with PolarisClient(str(srv.make_url("/polaris/default.aspx?ctx=7.1033.0.0.1")), *GOOD) as c:
        acct = await c.get_account()
        assert c.ctx == "7.1033.0.0.1"
        assert len(acct.checkouts) == 2 and len(acct.ready_for_pickup) == 1
        assert acct.next_due.title == "Dune"
        # simulate session expiry
        c._get_session().cookie_jar.clear()
        assert len(await c.get_holds()) == 3
    assert state["logins"] == 2


@pytest.mark.parametrize("url,base,ctx", [
    ("https://cat.example.org/polaris/default.aspx?ctx=3.1033.0.0.1", "https://cat.example.org/polaris/", "3.1033.0.0.1"),
    ("cat.example.org/polaris", "https://cat.example.org/polaris/", None),
    ("https://cat.example.org/Polaris/patronaccount/itemsout.aspx?ctx=5.1033.0.0.2#x", "https://cat.example.org/Polaris/", "5.1033.0.0.2"),
    ("https://pac.example.org/patronaccount/itemsout.aspx", "https://pac.example.org/", None),
])
def test_normalize_catalog_url(url, base, ctx):
    b, c = normalize_catalog_url(url)
    assert (str(b), c) == (base, ctx)


def test_normalize_rejects_garbage():
    with pytest.raises(ValueError):
        normalize_catalog_url("https://")


@pytest.mark.parametrize("bad", ["examplelibrary", "https:/x.org", "https//x.org", "a b.org", ""])
def test_normalize_rejects_typos(bad):
    with pytest.raises(ValueError):
        normalize_catalog_url(bad)


async def test_homepage_discovery(aiohttp_server):
    from aiohttp import web
    state = {"logins": 0}
    app = make_app(state)

    async def home(req):
        return web.Response(text='<a href="/polaris/default.aspx?ctx=7.1033.0.0.1">Catalog</a>',
                            content_type="text/html")
    app.router.add_get("/", home)
    srv = await aiohttp_server(app)
    async with PolarisClient(str(srv.make_url("/")), *GOOD) as c:
        assert (await c.verify_catalog()).endswith("/polaris/")
        assert c.ctx == "7.1033.0.0.1"
        assert len(await c.get_checkouts()) == 2


async def test_not_a_catalog(aiohttp_server):
    from aiohttp import web
    from aiopolaris_powerpac import PolarisNotCatalogError
    app = web.Application()

    async def home(req):
        return web.Response(text="<a href='/about'>About</a>", content_type="text/html")
    app.router.add_get("/", home)
    srv = await aiohttp_server(app)
    async with PolarisClient(str(srv.make_url("/")), *GOOD) as c:
        with pytest.raises(PolarisNotCatalogError):
            await c.get_checkouts()


async def test_details_page_relogs_after_session_expiry(server):
    from aiopolaris_powerpac import Checkout
    srv, state = server
    async with PolarisClient(str(srv.make_url("/polaris")), *GOOD) as c:
        await c.login()
        c._get_session().cookie_jar.clear()                  # session expired
        d = await c.get_item_details(Checkout(title="x", due_date=None, details_url="itemdetail.aspx?id=1"))
        assert d.item_barcode == "9000000001"
    assert state["logins"] == 2


async def test_logout_ends_session_and_next_call_logs_in(server):
    srv, state = server
    async with PolarisClient(str(srv.make_url("/polaris")), *GOOD) as c:
        await c.get_checkouts()
        await c.logout()
        await c.logout()                                    # no-op when logged out
        await c.get_checkouts()
    assert state["logins"] == 2


async def test_requests_are_paced(server, monkeypatch):
    import time as _time
    srv, _ = server
    async with PolarisClient(str(srv.make_url("/polaris")), *GOOD, request_interval=0.2) as c:
        t = _time.monotonic()
        await c.get_checkouts()       # GET logon, POST login (redirect followed), GET itemsout
        assert _time.monotonic() - t >= 0.38                # 2 gaps x 0.2 s

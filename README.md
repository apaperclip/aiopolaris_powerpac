# aiopolaris-powerpac

Async Python client for **Polaris PowerPAC** library catalogs: read your checkouts
and holds/requests. Built to back a Home Assistant custom integration.

Works with any library whose catalog is Polaris **PowerPAC** (URLs look like
`https://<catalog-host>/polaris/...aspx`). There are no built-in defaults; you
pass the catalog URL. Polaris libraries using Vega, Aspen or BiblioCommons
front ends are *not* supported.

### Catalog URL

Pass any URL from the catalog, e.g. the page you land on after logging in.
It is normalized to the `/polaris/` base, and the `ctx` query parameter
(`<org>.<lang>.x.x.x`, which selects the library within a consortium) is kept
if present. Use `normalize_catalog_url()` to validate user input.

## Usage

```python
from aiopolaris_powerpac import PolarisClient

async with PolarisClient(
    "https://catalog.example.org/polaris/default.aspx?ctx=3.1033.0.0.1",
    "2xxxxxxxxxxxxx",
    "1234",
) as client:
    acct = await client.get_account()
    for c in acct.checkouts:
        print(c.title, c.due_date, c.renewals_left, c.is_overdue())
    for h in acct.holds:
        print(h.title, h.status, h.queue_position, h.pickup_by)
```

In Home Assistant, pass a session with its **own cookie jar**:

```python
from homeassistant.helpers.aiohttp_client import async_create_clientsession
session = async_create_clientsession(hass)   # not async_get_clientsession!
client = PolarisClient(catalog_url, barcode, pin, session=session)
```

Exceptions: `PolarisAuthError` (→ `ConfigEntryAuthFailed`),
`PolarisConnectionError` (→ `UpdateFailed`), `PolarisParseError`.

> ⚠️ The catalog locks a card for 5 minutes after 5 bad logins. On
> `PolarisAuthError`, stop polling (raise `ConfigEntryAuthFailed`) — don't retry.

## Home Assistant usage

> Building the integration? Start with **[docs/HA_INTEGRATION_GUIDE.md](docs/HA_INTEGRATION_GUIDE.md)**
> — decisions, catalog facts, full API reference and the recommended design.

One call per check does everything in the right order:

```python
from aiopolaris_powerpac import CheckScope, PolarisClient, Tracker, run_check, summary

client = PolarisClient(catalog_url, barcode, pin, session=async_create_clientsession(hass),
                       status_overrides={"Active": "pending"})
tracker = Tracker.from_dict(await store.async_load())

result = await run_check(client, tracker, dt_util.now().date())   # CheckResult (full check)
# between full checks, only re-read the requests page (ready for pickup, position):
# result = await run_check(client, tracker, today, scope=CheckScope.REQUESTS)
await store.async_save(tracker.to_dict())
for event in result.events:                       # EventType values
    hass.bus.async_fire(f"polaris_powerpac_{event.type}", {...})

journeys = tracker.journeys(today)                # calendar: one event per book
metrics = summary(tracker, today)                 # sensors
```

`run_check` policy:

| Step | On failure |
|---|---|
| Account pages (checkouts + requests) | Raise; tracker untouched (no false "returned") |
| Details pages, new items only, max 20 per check | Skip that item, retry next check |
| One batched title search | Continue with previous counts |
| `PolarisAuthError` anywhere | Raise: stop polling, re-authenticate (avoids lockout) |

`scope=CheckScope.REQUESTS` reads only the requests page (plus details of new
requests) and leaves checked-out books untouched. If a request is no longer
listed, it also reads the checked-out page, so a picked-up book is recorded as a
loan linked to its request rather than a removed request.

Exceptions: `PolarisAuthError` → `ConfigEntryAuthFailed`; `PolarisConnectionError`,
`PolarisParseError` → `UpdateFailed`; `PolarisNotCatalogError` / `ValueError` → config flow error.

Everything exposed is HA-friendly: `int`, `float`, `date`, `StrEnum`
(`HoldStatus`, `JourneyState`, `EventType`, `RequestOutcome`, `ProjectionMethod`).

* **The catalog is the source of truth.** A successful check is applied as-is.
* **Journeys** (request → loan → return) map 1:1 to calendar events.
* **Estimated ready date**: status-based immediately (found, shipped, held); queue-based
  after 7 days of observation, seeded by the loan period learned from your checkouts.

## Being a good citizen to the library's server

* About **5 requests per daily check**: login only if the session expired, 2 account
  pages, details once per new item, 2 requests for all title counts (batched search).
* At least **1 second between requests** (`request_interval`), requests never run
  in parallel, no automatic retries, gzip, a 30 s timeout.
* Honest `User-Agent: aiopolaris-powerpac/<version> (personal library account sync; Home Assistant)`.
* Never retries a failed login: the catalog locks a card after 5 bad attempts.
* `logout()` ends the session on the server (optional, e.g. on unload).
* HTML parsing runs off the event loop (`parse_in_thread=True`).

## Development

```bash
uv sync
uv run pytest --cov      # 180+ tests; --cov fails below 95% coverage (branch coverage; currently 100%)
uv run mypy              # strict
uv run ruff check src tests
```

The tests include end-to-end runs against a fake PowerPAC site
(`tests/fake_catalog.py`, built from anonymised pages in `tests/fixtures/`): login,
session expiry, details pages in every URL style, batched title search, failures
and timeouts, secrets never logged, session injection, request pacing.

Home Assistant library rules covered by tests (`tests/test_quality.py`, `tests/test_e2e.py`):
async-only I/O with no blocking calls, injected `aiohttp` session never closed by the
client, strict typing with `py.typed`, minimal dependencies (`aiohttp`, `beautifulsoup4`),
distinct error types for mapping to `ConfigEntryAuthFailed` / `UpdateFailed`,
JSON-safe events and state (including state saved by older/newer versions), and
no credentials in logs, reprs or saved state.

CI (`.github/workflows/ci.yml`) runs ruff, mypy and the tests on Python 3.12–3.14
for every push and pull request.

### Releasing

Publishing uses [PyPI trusted publishing](https://docs.pypi.org/trusted-publishers/)
(`.github/workflows/publish.yml`): no API token is stored anywhere.

1. Bump `version` in `pyproject.toml`, run `uv lock`, commit, push.
2. On GitHub: **Releases → Draft a new release**, tag `v<version>` (e.g. `v0.10.0`),
   publish. The workflow reruns CI, checks the tag matches the version, builds and
   uploads to PyPI.

## CLI

```bash
export POLARIS_URL=... POLARIS_BARCODE=... POLARIS_PIN=...
uv run aiopolaris-powerpac            # print checkouts & holds
uv run aiopolaris-powerpac --dump fx --redact "Jane" --redact "Doe"  # scrubbed fixtures
uv run aiopolaris-powerpac https://catalog.example.org/polaris  # URL as arg
```

### Privacy

Run the CLI in your own terminal; use `read -rs POLARIS_PIN` so the PIN isn't
echoed or saved in shell history. Normal output contains only titles, dates and
hold status. `--dump` writes **scrubbed** fixtures:

- keeps only the checkouts/holds table; the rest of the page (name banner,
  account summary, scripts, ViewState) is dropped
- strips all attributes except what parsing needs (links → `#`, covers → `cover.gif`)
- redacts your card number, any `--redact` terms, emails, phone numbers,
  street addresses and 10+ digit numbers (except numbers labelled Item Barcode,
  ISBN/ISSN, UPC, LCCN, OCLC or Control Number, which identify a book, not you)
- re-parses the result and reports if parser output changed; writes nothing if
  no table is recognised

It's best-effort: read the files before sharing them.

## How it works

PowerPAC has no patron API, so this scrapes the ASP.NET WebForms pages:
`logon.aspx` (ViewState form post) → `patronaccount/itemsout.aspx` and
`patronaccount/requests.aspx`. Tables are parsed by **header text**, not column
position. Expired sessions are re-authenticated automatically.

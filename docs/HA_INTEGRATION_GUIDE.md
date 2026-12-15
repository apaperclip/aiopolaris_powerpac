# aiopolaris-powerpac: catalog facts and API reference

What this client relies on about Polaris PowerPAC catalogs, and its API.

> **Moved:** until 0.10.0 this file was the hand-off for building the Home Assistant integration. That design now
> lives with the integration, in [`docs/development/DESIGN.md`](https://github.com/apaperclip/polaris_powerpac_library/blob/main/docs/development/DESIGN.md)
> of [polaris_powerpac_library](https://github.com/apaperclip/polaris_powerpac_library), and so does the tracking
> (`Tracker`, `run_check`, `summary`, projections), which 0.11.0 removed from this library.

## 1. Polaris PowerPAC

### 1.1 System

* **Polaris** = the ILS (Clarivate, formerly Innovative). **PowerPAC** = its
  public web catalog / patron account site (ASP.NET WebForms). The catalog this was built
  against shows `Version: 8.1.7065.1 © 2026 Clarivate`.
* No patron API; the library scrapes HTML. PAPI (official API) needs staff keys.

### 1.2 Consortium catalogs and `ctx`

* Many libraries share one PowerPAC catalog as members of a consortium.
* A library's homepage links to the consortium catalog
  `https://<catalog-host>/polaris/…?ctx=<org>.1033.0.0.<n>`.
* `ctx` = `<org>.<lang>.x.x.x`; `<org>` selects the member library, 1033 = English.
* **The catalog URL must carry `ctx`**: without it, the search results show
  "System availability" and **omit "Current requests"** (`current_requests=None`).
  Homepage discovery finds the `ctx`. Config flow should warn if
  `client.ctx is None` after `verify_catalog()`.

### 1.3 Login and lockout

* Login: `logon.aspx` form (ViewState) with card number + PIN.
* Failed login message: "…card number or PIN you entered is incorrect… Login
  attempt N of 5; after 5 unsuccessful attempts, you will be unable to log in for
  5 minutes." Tracking key unknown (card number and/or IP).
* ⇒ **Never retry a failed login automatically.** On `PolarisAuthError` raise
  `ConfigEntryAuthFailed` and start re-auth.

### 1.4 Hold status labels (one library's renamed labels)

| Catalog label | Description on the site | Library `HoldStatus` |
|---|---|---|
| Requested | "Your reserve request has been received and you are on the waiting list." | `active` (waiting) |
| **Active** | "An item has been found to fill your request." | default `active` ⚠️ — **needs override → `pending`** |
| Shipped | "Your item is in transit to your pickup location." | `in_transit` |
| Held | "Your item is currently available for pick up." | `ready` |
| Suspended | "You have postponed the item and remain on the waiting list…" | `inactive` |
| Cancelled | "…you will be removed from the waiting list after 14 days." | `cancelled` |
| Unclaimed | "…held for more than 7 days and is no longer available for pick up." | `unclaimed` |
| Expired | "No items were found to fill your request in the specified time period." | `expired` |
| Not supplied | "No items were found to fill your request." | `not_supplied` |

Standard Polaris uses "Active" = waiting, "Pending" = found. So an integration should
let the user set `status_overrides`; for the library above the needed value is
`{"Active": "pending"}`. Without it a found copy is treated as still waiting.
Matching is case-insensitive and ignores trailing "(as of …)"/"[date]".

Status cells look like `Requested (since 12/11/2026)` or `Active (as of 12/11/2026)`
— both parsed into `status_date`.

### 1.5 Stable identifiers (confirmed from real link shapes)

| Thing | Link | Library field |
|---|---|---|
| Physical copy (loan) | `patronaccount/components/ajaxiteminfo.aspx?RecID=N&VendorObjID=&VendorID=N` | `Checkout.details_url`, `Checkout.item_id` (= RecID) |
| Request | `patronaccount/components/ajaxrequestdetails.aspx?ReqID=N&ReqTypID=N` | `Hold.details_url`, `Hold.hold_id` (= ReqID) |
| Title (bib record) | `search/title.aspx?…&cn=N` | `bib_id` |

No row positions or session values ⇒ safe identities across checks.

### 1.6 Page facts

* Items Out columns: Title, Due date, Renewals available, Call number, Owning
  library, Format (empty), Item Details link. **No author column.**
* Renewable rows have a checkbox ⇒ `can_renew`. Non-renewable rows had
  "reserved by another patron" as the block reason.
* Requests columns: Title (+ "by Author"), Status (+ date), Position ("56 of 56"),
  Pickup library, Format, information link. No request-date column; **Date Placed**
  is on the request details page.
* Item Details page: Title, Author, Publisher, Format, Item Barcode, Item call
  number, Owning library, Loaning Branch, Date of Checkout, Due date, Renewals
  Permitted (+ "Renewals denied because: …"). No requested date.
* Request details page: Title, Author, ISBN/ISSN, Format, Series, Status
  (`Active [12/11/2026]`), Date Placed, Activation date, Expiration Date, Pickup
  library, Process ("First available copy.").
* Public search (`ajaxResults.aspx`) per title: "Available copies: X (of Y)",
  "Current requests: N", author, format, year, series, ISBN. A Boolean search
  `CN=a OR CN=b …` returns many titles in one page (any `hpp` works; verified 23/23).
* Public availability (`ajaxavailability.aspx`) lists every copy with a status:
  `In`, `Out`, `Held`, `Transferred`, `On-Order`, `Shelving Cart`, …
  ("Available copies … of 87" **includes on-order copies**.)
* Lists are assumed unpaginated; the parser **refuses** pages showing
  "Page X of N" with N > 1 (raises `PolarisParseError`) to avoid false returns.

## 2. API reference (v0.11.0)

Import everything from `aiopolaris_powerpac`. Python ≥ 3.12. Dependencies:
`aiohttp>=3.9`, `beautifulsoup4>=4.12`. Ships `py.typed`; mypy strict clean.

### 2.1 Client

```python
PolarisClient(catalog_url: str, barcode: str, pin: str, *,
              ctx: str | None = None,
              status_overrides: dict[str, HoldStatus | str] | None = None,
              session: aiohttp.ClientSession | None = None,
              timeout: float = 30,
              parse_in_thread: bool = True,
              request_interval: float | None = None)   # default 1.0 s between requests
```

| Method | Requests | Notes |
|---|---|---|
| `await verify_catalog() -> str` | 1–3 | No login. Follows a homepage link to the catalog if needed. Returns base URL. Raises `PolarisNotCatalogError` / `PolarisConnectionError`. |
| `client.ctx`, `client.base_url` | – | After `verify_catalog()`; warn if `ctx is None`. |
| `await login()` | 2 | Raises `PolarisAuthError` with the catalog's message. Use in config flow to validate. |
| `await logout()` | 1 | Optional, e.g. on unload. |
| `await close()` | – | Closes only a session the client created itself. |
| `await get_account() -> Account` | 2 (+2 login if session expired) | `Account.checkouts`, `Account.holds` |
| `await get_item_details(checkout)` | 1 | Re-logs in once on session expiry. |
| `await get_request_details(hold)` | 1 | Same. |
| `await get_titles(bib_ids, *, copy_details_for=())` | 2 per 50 titles, +1 per id in `copy_details_for` | Public. |
| `await get_copy_status(bib_id) -> TitleInfo` | 2 | Public, any title: `.copies` (CopyCounts), `.branches`, author, ISBN, requests. For an HA action. |
| `normalize_catalog_url(url) -> (URL, ctx)` | – | Raises `ValueError` on typos (no TLD, spaces, `https:/x`). Use in config flow. |

Politeness built in: ≥1 s between requests, never parallel, no auto-retries,
gzip, 30 s timeout, honest UA `aiopolaris-powerpac/<ver> (personal library account
sync; Home Assistant)`, parsing in a worker thread.

**Session:** pass `async_create_clientsession(hass)` (own cookie jar). Do **not**
pass `async_get_clientsession(hass)` (shared jar).

### 2.2 Exceptions → HA mapping

| Exception | Meaning | In coordinator | In config flow |
|---|---|---|---|
| `PolarisAuthError` | Bad card/PIN or session couldn't be established | `ConfigEntryAuthFailed` (starts re-auth; stop polling) | error `invalid_auth` |
| `PolarisConnectionError` (`.status` = HTTP code or None) | Network/HTTP | `UpdateFailed` | `cannot_connect` |
| `PolarisParseError` | Unexpected page (layout change, paginated list) | `UpdateFailed` | `unknown` |
| `PolarisNotCatalogError` | URL isn't / doesn't link to a PowerPAC catalog | – | `not_catalog` |
| `ValueError` (from `normalize_catalog_url`/client ctor) | Malformed URL | – | `invalid_url` |

All inherit `PolarisError` except `ValueError`.

### 2.3 Models

All are dataclasses with `slots`; dates are `date`, enums are `StrEnum`.

| Model | Holds |
|---|---|
| `Account` | `checkouts: list[Checkout]`, `holds: list[Hold]`; `.overdue` |
| `Checkout` | one row of Items Out: title, due date, renewals left, `can_renew`, call number, owning library, `bib_id`, `item_id`, `details_url`; `days_until_due()`, `is_overdue()`, `days_overdue()` |
| `Hold` | one row of Requests: title, `status` (`HoldStatus`), `status_text`, `status_date`, queue position and length, pickup location and `pickup_by`, `hold_id`, `bib_id`, `details_url` |
| `ItemDetails` | a copy's Item Details page: barcode, owning and loaning branch, checkout date, renewals permitted and why they are denied |
| `RequestDetails` | a request's information page: date placed, activation and expiration dates, pickup library, process |
| `TitleInfo` | a title's public record: copies owned and available, current requests, and with availability `branches` and `copies` |

### 2.4 Copy breakdown

`CopyCounts(total, available, checked_out, held, in_transit, on_order,
in_processing, missing, other, labels)`, `.circulating`, `.as_dict()`,
`.summary()` → `"87 copies: 63 checked out, 11 held, 7 in transit, 6 on order"`.
`CopyStatus` enum:
`available, checked_out, held, in_transit, on_order, in_processing, missing, other`
("Shelving Cart" counts as available).

## 3. Known limitations

* Only tested against one library's catalog (Polaris 8.1). Parsers use
  header names and labels; other PowerPAC sites may need tweaks.
* Long lists might paginate (untested); the parser refuses paged pages, so a check
  fails rather than misreading a partial list.
* E-content (OverDrive/Libby) is not supported.

## 4. Glossary

| Term | Meaning |
|---|---|
| PowerPAC | Polaris's public catalog / patron website |
| ctx | catalog context `org.lang.x.x.x`; selects the member library |
| bib / cn | title record number (`cn=` in links) |
| RecID / item_id | a physical copy's record id |
| ReqID / hold_id | a request's id |

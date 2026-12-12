"""Properties Home Assistant expects of a library dependency.

Maps to the integration quality scale's library rules: async dependency,
injectable web session, strict typing, no secrets in logs/reprs/state, a small
and honest dependency footprint, JSON-safe data, and stable error types.
"""

import ast
import enum
import inspect
import json
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest

import aiopolaris_powerpac
from aiopolaris_powerpac import (
    PolarisAuthError,
    PolarisClient,
    PolarisConnectionError,
    PolarisError,
    PolarisNotCatalogError,
    PolarisParseError,
    Tracker,
    run_check,
)

PKG = Path(aiopolaris_powerpac.__file__).parent
ROOT = PKG.parent.parent
LIBRARY_MODULES = [p for p in sorted(PKG.glob("*.py")) if p.name != "__main__.py"]   # CLI may print/prompt


# --------------------------------------------------------------------------- #
# async-dependency / no blocking I/O
# --------------------------------------------------------------------------- #

def test_every_client_io_method_is_a_coroutine():
    io_methods = ["verify_catalog", "login", "logout", "close", "get_account", "get_checkouts",
                  "get_holds", "get_item_details", "get_request_details", "get_titles",
                  "get_title_info", "get_copy_status", "fetch_details_page", "fetch_raw"]
    for name in io_methods:
        assert inspect.iscoroutinefunction(getattr(PolarisClient, name)), name
    assert inspect.iscoroutinefunction(run_check)


def test_library_code_does_no_blocking_io():
    banned_modules = {"requests", "urllib3", "httpx", "urllib.request", "http.client", "socket",
                      "subprocess", "smtplib", "ftplib", "sqlite3"}
    banned_calls = {"open", "print", "input", "exec", "eval"}
    problems = []
    for path in LIBRARY_MODULES:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                problems += [f"{path.name}: import {a.name}" for a in node.names if a.name in banned_modules]
            elif isinstance(node, ast.ImportFrom) and node.module in banned_modules:
                problems.append(f"{path.name}: from {node.module}")
            elif isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id in banned_calls:
                    problems.append(f"{path.name}:{node.lineno}: {f.id}()")
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                        and (f.value.id, f.attr) == ("time", "sleep"):
                    problems.append(f"{path.name}:{node.lineno}: time.sleep()")
    assert problems == []


# --------------------------------------------------------------------------- #
# strict typing, packaging, dependencies
# --------------------------------------------------------------------------- #

def test_package_ships_type_information():
    assert (PKG / "py.typed").is_file()


def test_pyproject_metadata_and_minimal_dependencies():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    deps = {d.split(">")[0].split("=")[0].split("<")[0].strip() for d in meta["dependencies"]}
    assert deps == {"aiohttp", "beautifulsoup4"}                  # HA already ships aiohttp
    assert meta["requires-python"].startswith(">=3.")
    assert meta["license"] and meta["readme"] and meta["description"]
    assert version("aiopolaris-powerpac") == meta["version"]          # installed == declared
    assert (ROOT / "LICENSE").is_file() and (ROOT / meta["readme"]).is_file()


def test_public_api_is_importable_and_enums_are_strenums():
    assert len(set(aiopolaris_powerpac.__all__)) == len(aiopolaris_powerpac.__all__)
    enums = []
    for name in aiopolaris_powerpac.__all__:
        obj = getattr(aiopolaris_powerpac, name)                      # AttributeError = broken export
        if isinstance(obj, type) and issubclass(obj, enum.Enum):
            enums.append(name)
            assert issubclass(obj, enum.StrEnum), name              # JSON/HA friendly
    assert set(enums) >= {"HoldStatus", "JourneyState", "EventType", "RequestOutcome",
                          "ProjectionMethod", "CopyStatus", "StepKind"}


# --------------------------------------------------------------------------- #
# stable error types for config flow / coordinator mapping
# --------------------------------------------------------------------------- #

def test_error_types_are_distinct_so_ha_can_map_them():
    kinds = [PolarisAuthError, PolarisConnectionError, PolarisParseError, PolarisNotCatalogError]
    for kind in kinds:
        assert issubclass(kind, PolarisError) and not issubclass(kind, ValueError)
    for a in kinds:
        for b in kinds:
            if a is not b:
                # catching one (e.g. a connection error -> UpdateFailed) must never swallow another
                assert not issubclass(a, b), (a, b)
    assert PolarisConnectionError("x").status is None
    assert PolarisConnectionError("x", 503).status == 503


def test_error_messages_are_user_presentable():
    assert str(PolarisAuthError("Card number or PIN is incorrect")) == "Card number or PIN is incorrect"
    assert "404" in str(PolarisConnectionError("HTTP 404 for https://example.org/", 404))


# --------------------------------------------------------------------------- #
# secrets and stored data
# --------------------------------------------------------------------------- #

async def test_credentials_are_not_in_reprs_or_saved_state(catalog_factory):
    from datetime import date

    from fake_catalog import CTX  # noqa: F401

    card, pin = "29999000111222", "73914"
    fake, url, _ = await catalog_factory(good=(card, pin))
    client = PolarisClient(url, card, pin)
    tracker = Tracker()
    async with client:
        await run_check(client, tracker, date(2026, 12, 11))
    for text in (repr(client), str(client), json.dumps(tracker.to_dict())):
        assert card not in text and pin not in text
    for j in tracker.journeys(date(2026, 12, 11)):
        row = json.dumps(j.as_row())
        assert card not in row and pin not in row


@pytest.mark.parametrize("module", [p.name for p in LIBRARY_MODULES])
def test_library_modules_never_log_secret_variables(module):
    """No f-string/format in a log call touches the card or PIN attributes."""
    tree = ast.parse((PKG / module).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in {"debug", "info", "warning", "error", "exception", "critical"}:
            for arg in node.args:
                src = ast.unparse(arg)
                assert "_pin" not in src and "_barcode" not in src, f"{module}:{node.lineno}"


# --------------------------------------------------------------------------- #
# the client is a polite, reusable object
# --------------------------------------------------------------------------- #

def test_client_defaults_are_polite(monkeypatch):
    from aiopolaris_powerpac import client as client_module

    monkeypatch.undo()                  # conftest zeroes the pacing for speed; we want the real default
    assert client_module.DEFAULT_REQUEST_INTERVAL >= 1.0
    sig = inspect.signature(PolarisClient.__init__)
    assert sig.parameters["timeout"].default <= 60
    assert sig.parameters["parse_in_thread"].default is True
    assert "session" in sig.parameters                             # inject-websession
    ua = client_module._HEADERS["User-Agent"]
    assert "aiopolaris-powerpac/" in ua and "Mozilla" not in ua        # honest, not browser spoofing

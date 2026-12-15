"""Async client for Polaris PowerPAC library catalogs."""

from .client import PolarisClient, normalize_catalog_url
from .exceptions import (
    PolarisAuthError,
    PolarisConnectionError,
    PolarisError,
    PolarisNotCatalogError,
    PolarisParseError,
)
from .models import (
    Account,
    BranchAvailability,
    Checkout,
    CopyCounts,
    CopyStatus,
    Hold,
    HoldStatus,
    ItemDetails,
    RequestDetails,
    TitleInfo,
)

__all__ = [
    "Account",
    "BranchAvailability",
    "Checkout",
    "CopyCounts",
    "CopyStatus",
    "Hold",
    "HoldStatus",
    "ItemDetails",
    "PolarisAuthError",
    "PolarisClient",
    "PolarisConnectionError",
    "PolarisError",
    "PolarisNotCatalogError",
    "PolarisParseError",
    "RequestDetails",
    "TitleInfo",
    "normalize_catalog_url",
]

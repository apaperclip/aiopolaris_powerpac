class PolarisError(Exception):
    """Base error."""


class PolarisAuthError(PolarisError):
    """Bad card number / PIN, or session could not be established."""


class PolarisConnectionError(PolarisError):
    """Network failure or unexpected HTTP status."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class PolarisNotCatalogError(PolarisError):
    """The URL is reachable but isn't (and doesn't link to) a PowerPAC catalog."""


class PolarisParseError(PolarisError):
    """Page structure was not what we expected."""

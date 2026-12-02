"""Exception types shared across modules."""


class HubError(Exception):
    """Base class; messages are safe to show to users (no secrets)."""


class CapabilityError(HubError):
    """A feature needs an optional dependency or service that is not available."""

    def __init__(self, message: str, requires=None):
        super().__init__(message)
        self.requires = list(requires or [])


class UnsupportedFormat(HubError):
    pass


class ParseError(HubError):
    pass


class ConnectorError(HubError):
    pass


class FilterRequired(ConnectorError):
    """Raised when a source would collect everything because no filter is configured (email)."""


class PathNotAllowed(ConnectorError):
    pass


class AuthError(ConnectorError):
    """Credentials/login of a source expired or were rejected (drives the auth_expired notification)."""

"""Errors suitable for forwarding to an API client."""


class UpstreamError(Exception):
    """A failure with a downstream HTTP status and machine-readable code."""

    def __init__(self, message: str, status: int = 502, code: str = "upstream_error"):
        super().__init__(message)
        self.status = status
        self.code = code

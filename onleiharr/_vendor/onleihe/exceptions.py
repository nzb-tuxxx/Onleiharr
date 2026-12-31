import re


class OnleiheError(Exception):
    """Base exception for onleihe."""


class OnleiheAPIError(OnleiheError):
    def __init__(self, message: str, *, status_code: int | None = None, payload=None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload
        self.before_submission = False
        self.after_lend = False
        self.transport_error: str | None = None

    @property
    def message_id(self) -> str | None:
        """Expose a bounded technical identifier without free-form server text."""
        value = self.payload.get("messageId") if isinstance(self.payload, dict) else None
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", value):
            return value
        return None


class OnleiheAuthError(OnleiheAPIError):
    """Raised when authentication or token refresh fails."""


class OnleiheNotFoundError(OnleiheAPIError):
    """Raised when the API reports a missing entity."""


class UnsupportedEndpointError(OnleiheError):
    """Raised for known missing API coverage."""

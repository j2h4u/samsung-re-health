from __future__ import annotations


class SamsungHealthError(Exception):
    """Base exception for all Samsung Health Cloud errors."""


# Backward-compatible alias
SamsungHealthCloudError = SamsungHealthError


class AuthenticationError(SamsungHealthError):
    """Raised when authentication fails, credentials are missing, or tokens are expired."""


class MissingFileError(SamsungHealthError, FileNotFoundError):
    """A required local file is absent."""


class NetworkError(SamsungHealthError):
    """Raised when remote communication with Samsung Cloud endpoints fails."""


class StateError(SamsungHealthError):
    """Raised when local filesystem state, cache, or lock files are corrupted or invalid."""


class UsageError(SamsungHealthError):
    """Raised when invalid parameters, arguments, or ranges are provided."""


class DataError(SamsungHealthError):
    """Raised when health records or responses cannot be parsed or validated."""


class SchemaError(SamsungHealthError):
    """Raised when schema validation or manifest resolution fails."""


class RateLimitError(SamsungHealthError):
    """Raised when Samsung Cloud rate limits or throttling are encountered."""


class DownloadBudgetExceededError(SamsungHealthError):
    """Raised when a synchronization reaches its allowed HTTP response bytes."""


class DuplicateSnapshotCursorError(SamsungHealthError):
    """A snapshot continuation was already accepted."""


class DocumentRequestError(SamsungHealthError):
    """A document request returned an HTTP error."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"document GET failed with HTTP {status_code}")


class SavedSnapshotCursorRejectedError(SamsungHealthError):
    """The upstream service rejected a saved snapshot continuation."""


DownloadBudgetExceeded = DownloadBudgetExceededError
DuplicateSnapshotCursor = DuplicateSnapshotCursorError
SavedSnapshotCursorRejected = SavedSnapshotCursorRejectedError

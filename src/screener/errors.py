"""Errors. Messages never echo secrets or paths."""


class ScreenerError(Exception):
    """Base class; `code` is a fixed vocabulary word."""
    code = "error"

    def __init__(self, reason: str = ""):
        super().__init__(reason)
        self.reason = reason


class ProfileError(ScreenerError):
    code = "invalid_profile"


class EventError(ScreenerError):
    code = "invalid_event"


class SnapshotError(ScreenerError):
    code = "invalid_snapshot"

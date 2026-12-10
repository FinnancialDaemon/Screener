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


class FeederError(ScreenerError):
    """A DataFeeder read failed. `dependency` is True when the caller should record a run with complete=false and exit 3."""
    code = "feeder_unavailable"
    dependency = True


class FeederAuthError(FeederError):
    """401 or 403: the token is missing, expired or lacks the scope."""


class FeederUnavailable(FeederError):
    """429, 5xx, timeout or connection failure, after the bounded retries."""


class FeederPartialRead(FeederError):
    """The body ended before its announced length (retried, then failed)."""


class FeederMalformed(FeederError):
    """The answer was not the JSON shape the contract promises."""


class FeederNotFound(FeederError):
    """404: the list or symbol is unknown. Not a dependency outage; the caller decides (`list_missing`, `no_quote`)."""
    code = "not_found"
    dependency = False


class FeederRejected(FeederError):
    """Any other 4xx (a bug in the request, for example 422)."""
    code = "feeder_rejected"
    dependency = False


class FeederConfigError(FeederError):
    """Bad base URL or token file."""
    code = "invalid_feeder_config"
    dependency = False


class ConfigError(ScreenerError):
    code = "config"


class DatabaseError(ScreenerError):
    """The database cannot be reached or refused us. The reason is a fixed word, never driver text (it can hold a DSN)."""
    code = "database_unavailable"


class JobBusy(ScreenerError):
    code = "job_busy"


class HubConfigError(ScreenerError):
    """Bad EventHub url or token file (events stay queued)."""
    code = "invalid_eventhub_config"


class HubUnavailable(ScreenerError):
    """EventHub unreachable or timed out."""
    code = "eventhub_unavailable"


# Exit codes of every command (screener.md section 2 and 10).
EXIT_OK = 0          # done
EXIT_FAILED = 1      # refused or failed
EXIT_USAGE = 2       # bad command line
EXIT_UNAVAILABLE = 3  # dependency down, job lock held, or end of day not yet complete
EXIT_NO_POLICY = 4   # no active profile or required settings unset: nothing was done

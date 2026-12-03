"""Exceptions shared across CourtListener apps."""

from juriscraper.lib.exceptions import PacerLoginException


class ScrapeFailed(Exception):
    """Raised when a scraper fails for some reason."""


class CourtQueryError(Exception):
    """A court-report operation failed at a retryable step.

    Chain the original exception so callers can choose their retry policy
    without catching unrelated failures from the surrounding workflow.
    """


class IQuerySaveError(Exception):
    """Saving iquery metadata failed before storing its tags and HTML."""


class ConfigurationException(Exception):
    """Raised when required configuration is not set."""


class SubscriptionFailure(Exception):
    """Raised when subscribing to case updates fails."""


class NoSuchKey(Exception):
    """Raised when an S3 key does not exist."""


class AcmsLoginError(PacerLoginException):
    """An ACMS docket lookup failed at the login or token step.

    Raised in place of juriscraper's PacerLoginException on the ACMS path so
    callers can fail the operation at once instead of retrying it.
    """

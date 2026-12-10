"""Helpers that prepare events before they are sent to Sentry.

The Sentry settings import this module while Django is still loading, so it
must not import models or anything else that needs the app registry.
"""

import sys
from contextvars import ContextVar
from typing import Any, cast
from urllib.parse import urlsplit

from django.http import HttpRequest
from django.urls import resolve
from sentry_sdk.types import Event, Hint


def fingerprint_sentry_error(event: Event, hint: Hint) -> Event:
    """Captures fingerprint information from logger.error call, if present.

    logger.error calls allow to pass an `extra` dictionary with arbitrary keys
    We use this to pass a `fingerprint` key. The value should be a list.
    For example:
    error.log(extra={"fingerprint": [court_id, "citation-not-found"]})

    By default, Sentry events are grouped into issues using Sentry's
    internal algorithms.
    By passing an explicit `fingerprint` key in the `event` dictionary,
    we can force the grouping of all events with the same fingerprint
    making Sentry's issues more granular and useful.

    Args:
        event: event dict to be sent to Sentry
        hint: dict with extra information about the event

    Returns:
        the event that will be sent to Sentry,
                with explicit fingerprint values
    """
    fingerprint = event.get("extra", {}).pop("fingerprint", [])
    if isinstance(fingerprint, list) and fingerprint:
        event["fingerprint"] = fingerprint

    return event


# The frames Django's @sensitive_variables and @sensitive_post_parameters
# decorators put around the (sync) functions they mark, as (module, function).
_SENSITIVE_VARIABLES_FRAME = (
    "django.views.decorators.debug",
    "sensitive_variables_wrapper",
)
_SENSITIVE_POST_PARAMETERS_FRAME = (
    "django.views.decorators.debug",
    "sensitive_post_parameters_wrapper",
)

# URLs that carry a secret in their path, as the URL's name and the position or
# name of the argument that holds it.
_SECRET_URL_ARGUMENTS: dict[str, int | str] = {
    "email_confirm": 0,
    "confirm_password": "token",
}

# Both secrets are about 40 characters long. Anyone can request these URLs with
# a made-up value, and replacing a short one all over the event would mangle it.
_MIN_SECRET_LENGTH = 20

# The URLs above are under 80 characters long, so longer paths can't hold one
# of their secrets and are skipped without resolving them.
_MAX_SECRET_URL_LENGTH = 128

# The request being handled, set by cl.lib.middleware.SentryRequestMiddleware.
# It lets the hook see the mark @sensitive_post_parameters leaves on the
# request, which outlives the decorated call (e.g. while Django renders the
# view's TemplateResponse), and the secrets in the request's URL.
sentry_request: ContextVar[HttpRequest | None] = ContextVar(
    "sentry_request", default=None
)


def _stacks(event: dict[str, Any], key: str) -> list[list[dict[str, Any]]]:
    """Return the frame lists of an event's exceptions or threads."""
    return [
        (value.get("stacktrace") or {}).get("frames", [])
        for value in (event.get(key) or {}).get("values", [])
    ]


def _first(frames: list[dict[str, Any]], location: tuple[str, str]) -> int:
    """Return the index of the first frame at a location, or -1 if none is."""
    for i, frame in enumerate(frames):
        if (frame.get("module"), frame.get("function")) == location:
            return i
    return -1


def _running_under(location: tuple[str, str]) -> bool:
    """Is the code running right now called from a frame at a location?

    Sentry calls before_send in the thread that captured the event, while the
    capturing code is still running, so this sees the wrappers around an
    error that was caught and logged inside a marked function. Its own
    traceback starts where it was caught, below the wrapper.
    """
    module, function = location
    frame = sys._getframe()
    while frame is not None:
        if (
            frame.f_code.co_name == function
            and frame.f_globals.get("__name__") == module
        ):
            return True
        frame = frame.f_back
    return False


def _scrub_exception_variables(exceptions: list[list[dict[str, Any]]]) -> None:
    """Drop the local variables of exception frames under @sensitive_variables.

    Takes the frame lists of an event's exceptions, ordered the way Sentry
    orders them: the earliest cause first, the exception that was raised last.
    """
    if _running_under(_SENSITIVE_VARIABLES_FRAME):
        # Captured inside a marked function, so every exception in the event
        # was caught there and its frames are all on the marked side.
        for frames in exceptions:
            for frame in frames:
                frame.pop("vars", None)
        return

    if not any(
        _first(frames, _SENSITIVE_VARIABLES_FRAME) >= 0
        for frames in exceptions
    ):
        return

    # A chained exception only has the frames from where it was raised to
    # where it was caught. Those can belong to a marked function even when
    # they sit before a wrapper, e.g. a marked function that catches an error
    # from another marked function. So chained exceptions are scrubbed in
    # full. Only the last exception, which propagated out, keeps the frames
    # before its wrapper: those are the callers of the marked function.
    *chained, last = exceptions
    for frames in chained:
        for frame in frames:
            frame.pop("vars", None)
    start = _first(last, _SENSITIVE_VARIABLES_FRAME)
    for frame in last[max(start, 0) :]:
        frame.pop("vars", None)


def scrub_sensitive_data(event: dict[str, Any]) -> dict[str, Any]:
    """Hide data marked with Django's sensitive_* decorators from Sentry.

    Django hides what these decorators mark in its own error reports, but
    Sentry doesn't know about them. This applies them to Sentry events, more
    strictly than Django does:

    - Under @sensitive_variables, every local variable is dropped, in the
      decorated function and in everything it calls (e.g. Django's
      serializer), not just the named variables. That covers errors raised
      through the function, errors it catches and logs, and every exception
      chained to them.
    - Under @sensitive_post_parameters, the whole request body is dropped,
      not just the named fields. That holds for the rest of the request,
      including errors while rendering the view's response.

    Caveats: Django tracks async functions differently, so this only works on
    sync functions. The request body check needs SentryRequestMiddleware to
    cover errors raised after the decorated view returns.

    Args:
        event: event dict to be sent to Sentry

    Returns:
        the same event, with the sensitive data removed
    """
    exceptions = _stacks(event, "exception")
    threads = _stacks(event, "threads")

    _scrub_exception_variables(exceptions)
    for frames in threads:
        start = _first(frames, _SENSITIVE_VARIABLES_FRAME)
        if start < 0:
            continue
        # Frames run from the outermost call to the innermost, so every frame
        # after the wrapper was called on the marked function's behalf.
        for frame in frames[start:]:
            frame.pop("vars", None)

    request = event.get("request") or {}
    if "data" in request and (
        getattr(sentry_request.get(), "sensitive_post_parameters", None)
        or _running_under(_SENSITIVE_POST_PARAMETERS_FRAME)
        or any(
            _first(frames, _SENSITIVE_POST_PARAMETERS_FRAME) >= 0
            for frames in exceptions + threads
        )
    ):
        request["data"] = "[Filtered]"
    return event


def _get_url_secret(path: str) -> str | None:
    """Return the secret in a URL's path, or None if it doesn't have one."""
    if len(path) > _MAX_SECRET_URL_LENGTH:
        return None
    try:
        # Not request.resolver_match, which isn't set yet when a middleware
        # fails before Django resolves the URL.
        match = resolve(path)
    except Exception:
        # Sentry drops the event if before_send fails, and an unknown path or
        # a broken URLconf is no reason to lose the report.
        return None

    argument = _SECRET_URL_ARGUMENTS.get(match.view_name)
    if argument is None:
        return None
    secret = (
        match.args[argument]
        if isinstance(argument, int)
        else match.kwargs[argument]
    )
    return secret if len(secret) >= _MIN_SECRET_LENGTH else None


def _get_request_secrets(request: HttpRequest) -> set[str]:
    """Return the secrets in the path of a request and of its referrer."""
    paths = [request.path_info]
    try:
        paths.append(urlsplit(request.headers.get("referer", "")).path)
    except ValueError:
        # The client controls this header, so it may not be a valid URL.
        pass
    return {secret for path in paths if (secret := _get_url_secret(path))}


def _redact(value: Any, secrets: set[str]) -> Any:
    """Return a copy of some event data with the secrets in it filtered."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[Filtered]")
        return value
    if isinstance(value, dict):
        return {
            _redact(key, secrets): _redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item, secrets) for item in value]
    return value


def redact_url_secrets(event: dict[str, Any]) -> dict[str, Any]:
    """Hide the secrets in the current request's URL from a Sentry event.

    A URL's arguments show up well outside the view they belong to: in the
    request's URL, in the local variables of the code that calls the view, and
    in the repr of the request. So their values are looked for in the whole
    event. Add the URLs to check to _SECRET_URL_ARGUMENTS.

    Caveats: This needs SentryRequestMiddleware to know the request, so it
    does nothing for errors raised outside of one.

    Args:
        event: event dict to be sent to Sentry

    Returns:
        the event, or a copy without the secrets if the URL has any
    """
    request = sentry_request.get()
    if request is None:
        return event
    if not (secrets := _get_request_secrets(request)):
        return event
    return _redact(event, secrets)


def before_send(event: Event, hint: Hint) -> Event:
    """Prepare an event for Sentry: scrub sensitive data, then fingerprint it.

    Args:
        event: event dict to be sent to Sentry
        hint: dict with extra information about the event

    Returns:
        the event that will be sent to Sentry
    """
    # Event is a TypedDict over the plain dict the helpers work on.
    scrubbed = scrub_sensitive_data(cast(dict[str, Any], event))
    scrubbed = redact_url_secrets(scrubbed)
    return fingerprint_sentry_error(cast(Event, scrubbed), hint)

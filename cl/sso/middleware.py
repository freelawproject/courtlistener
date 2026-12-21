"""Middleware that re-checks sessions against the SSO policy."""

from typing import Any
lazy from collections.abc import Callable

from asgiref.sync import iscoroutinefunction, sync_to_async
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import SESSION_KEY, logout
from django.contrib.auth.models import User
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.decorators import sync_and_async_middleware

from cl.lib.redis_utils import suppress_redis_write_errors
from cl.sso.events import record_auth_event
from cl.sso.models import AuthMethod, AuthOutcome
from cl.sso.policy import refusal_message, requirement_for_user, sso_start_url
from cl.sso.sessions import SSO_ORGANIZATION_KEY


def policy_checked_key(session_key: str) -> str:
    """Cache key marking a session as recently checked."""
    return f"sso:policy-ok:{session_key}"


def enforce_sso_session(request: HttpRequest) -> HttpResponse | None:
    """End sessions that the SSO policy no longer allows.

    Turning on SSO enforcement (for a domain, or for staff) mustn't leave
    people who signed in with a password still signed in. Each session is
    checked at most every SSO_POLICY_RECHECK_SECONDS. The mark lives in the
    cache, since writing it to the session would renew the session's expiry.

    A session is allowed if no requirement applies, or if it came from the
    IdP of the organization the requirement names.

    :param request: The current request.
    :return: A redirect to the SSO page if the session was ended, else None.
    """
    session = getattr(request, "session", None)
    if session is None or SESSION_KEY not in session:
        return None
    session_key = session.session_key
    if session_key and cache.get(policy_checked_key(session_key)):
        return None

    user = request.user
    if not isinstance(user, User):
        return None
    requirement = requirement_for_user(user)
    if requirement is None or (
        session.get(SSO_ORGANIZATION_KEY) == requirement.organization.pk
    ):
        if session_key:
            # Losing the mark only means checking again on the next request.
            with suppress_redis_write_errors("SSO policy check"):
                cache.set(
                    policy_checked_key(session_key),
                    True,
                    settings.SSO_POLICY_RECHECK_SECONDS,
                )
        return None

    record_auth_event(
        request=request,
        method=AuthMethod.PASSWORD,
        outcome=AuthOutcome.REFUSED,
        user=user,
        detail="ended a session SSO policy no longer allows",
    )
    email = user.email
    logout(request)
    messages.warning(request, refusal_message(requirement, email))
    return HttpResponseRedirect(
        sso_start_url(email=email, next_url=request.get_full_path())
    )


@sync_and_async_middleware
def SSOSessionMiddleware(
    get_response: Callable[[HttpRequest], Any],
) -> Callable[[HttpRequest], Any]:
    """Run ``enforce_sso_session`` on every request.

    Supports both sync and async views, so it doesn't force async views
    through a thread.
    """
    if iscoroutinefunction(get_response):

        async def async_middleware(request: HttpRequest) -> HttpResponse:
            """Enforce SSO, then await the next handler."""
            response = await sync_to_async(enforce_sso_session)(request)
            return response or await get_response(request)

        return async_middleware

    def middleware(request: HttpRequest) -> HttpResponse:
        """Enforce SSO, then call the next handler."""
        return enforce_sso_session(request) or get_response(request)

    return middleware

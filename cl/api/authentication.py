"""REST API authentication classes that route eligible reads to a replica."""

from typing import TYPE_CHECKING
lazy from contextvars import Token

from oauth2_provider.contrib.rest_framework import OAuth2Authentication
from rest_framework import exceptions
from rest_framework.authentication import (
    BasicAuthentication,
    SessionAuthentication,
    TokenAuthentication,
    get_authorization_header,
)
from waffle import flag_is_active
lazy from django.http import HttpRequest
lazy from rest_framework.request import Request

from cl.api.routers import (
    SAFE_METHODS,
    is_replica_configured,
    is_replica_routing_active,
    set_replica_routing,
)
from cl.sso.events import record_auth_event
from cl.sso.models import AuthMethod, AuthOutcome
from cl.sso.policy import requirement_for_user

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser


def _activate_replica_routing(
    request: Request,
    user: AbstractBaseUser | AnonymousUser | None = None,
) -> None:
    """Enables replica routing for eligible requests.

    This helper evaluates whether the current request should be routed to
    a read replica. It is intended to be called *after* DRF authentication,
    when the effective user is known, so per-user feature flag targeting
    behaves correctly.

    If enabled, the resulting ContextVar token is stored on the underlying
    Django request object so that middleware can reset it after the response.

    Args:
        request: The DRF request instance.
        user: The authenticated user resolved by DRF. Must be passed
            explicitly because ``request.user`` is not yet assigned when
            ``authenticate()`` returns.
    """
    django_request: HttpRequest = request._request

    if is_replica_routing_active():
        return
    if django_request.method not in SAFE_METHODS:
        return
    if not is_replica_configured():
        return

    # Temporarily override the request user so waffle flag evaluation
    # can use the authenticated user for targeting.
    original_user = getattr(django_request, "user", None)
    if user is not None and user.is_authenticated:
        django_request.user = user  # type: ignore[assignment]

    try:
        if not flag_is_active(django_request, "replica-reads"):
            return
    finally:
        # Always restore the original user to avoid side effects.
        django_request.user = original_user  # type: ignore[assignment]

    # Enable replica routing via ContextVar and store the token so it
    # can be reset later
    token: Token[bool] = set_replica_routing(True)
    django_request._replica_routing_token = token  # type: ignore[attr-defined]


class ReplicaRoutingBasicAuthentication(BasicAuthentication):
    """BasicAuthentication that activates replica routing after auth.

    Refuses accounts that must sign in through SSO: a username and password
    sent with every request would otherwise get around the organization's
    IdP, and its MFA. Those accounts use API tokens or OAuth instead.
    """

    def authenticate(self, request: Request):
        """Authenticate, then activate replica routing if a user was found."""
        result = super().authenticate(request)
        if result is None:
            return result
        user = result[0]
        if requirement := requirement_for_user(user):
            record_auth_event(
                request=request._request,
                method=AuthMethod.BASIC_AUTH,
                outcome=AuthOutcome.REFUSED,
                user=user,
                detail=f"SSO required ({requirement.reason})",
            )
            raise exceptions.AuthenticationFailed(
                "This account signs in through single sign-on, so it can't "
                "use HTTP Basic authentication. Use an API token instead."
            )
        _activate_replica_routing(request, user)
        return result


class ReplicaRoutingTokenAuthentication(TokenAuthentication):
    """TokenAuthentication that activates replica routing after auth."""

    def authenticate(self, request: Request):
        """Authenticate, then activate replica routing if a user was found."""
        result = super().authenticate(request)
        if result is not None:
            _activate_replica_routing(request, result[0])
        return result


class InsufficientScope(exceptions.PermissionDenied):
    """A valid bearer token that lacks the ``api`` scope (RFC 6750 §3.1)."""

    auth_header = 'Bearer realm="api", error="insufficient_scope", scope="api"'


class ReplicaRoutingOAuth2Authentication(OAuth2Authentication):
    """OAuth2Authentication that requires the ``api`` scope and activates replica routing after auth."""

    def authenticate(self, request: Request):
        """Authenticate a bearer token, then activate replica routing.

        Raises:
            InsufficientScope: If the token lacks the ``api`` scope.
            exceptions.AuthenticationFailed: If a bearer token was sent but
                is invalid or expired.
        """
        result = super().authenticate(request)
        if result is not None:
            user, token = result
            if not token.allow_scopes(["api"]):
                raise InsufficientScope(
                    "This bearer token does not have the api scope."
                )
            _activate_replica_routing(request, user)
            return result
        auth = get_authorization_header(request).split()
        if auth and auth[0].lower() == b"bearer":
            raise exceptions.AuthenticationFailed(
                "Invalid or expired bearer token."
            )
        return None


class ReplicaRoutingSessionAuthentication(SessionAuthentication):
    """SessionAuthentication that activates replica routing after auth.

    This MUST be the last class in DEFAULT_AUTHENTICATION_CLASSES.
    Calls the helper unconditionally so anonymous users (where all
    auth classes return None) also get replica routing.
    """

    def authenticate(self, request: Request):
        """Authenticate, then activate replica routing even if no user was found."""
        result = super().authenticate(request)
        _activate_replica_routing(
            request, result[0] if result is not None else None
        )
        return result

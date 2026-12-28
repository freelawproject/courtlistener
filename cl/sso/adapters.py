"""allauth adapters that keep CourtListener's own account views and SSO linking rules."""

import logging
from typing import Any

from allauth.account.adapter import DefaultAccountAdapter
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.providers.base.constants import AuthError
lazy from allauth.socialaccount.models import SocialLogin
lazy from allauth.socialaccount.providers.base import Provider
lazy from django.http import HttpRequest

from cl.sso.events import record_auth_event
from cl.sso.linking import resolve_sso_login
from cl.sso.models import AuthEvent, AuthMethod, AuthOutcome, SSOConnection

logger = logging.getLogger(__name__)


class AccountAdapter(DefaultAccountAdapter):
    """allauth account adapter for a site that keeps its own account views.

    CourtListener's ``register`` view is the only way to create a password
    account, so allauth's own signup stays closed.
    """

    def is_open_for_signup(self, request: HttpRequest) -> bool:
        """Refuse allauth's local signup; use the ``register`` view instead.

        :param request: The current request.
        :return: Always False.
        """
        return False


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """allauth adapter that hands SSO logins to CourtListener's rules.

    ``resolve_sso_login`` links or creates the account before allauth
    logs anybody in, so allauth's own signup flow (and its email-based
    linking) never runs.
    """

    def pre_social_login(
        self, request: HttpRequest, sociallogin: SocialLogin
    ) -> None:
        """Link the IdP identity to a CourtListener account, or refuse it.

        :param request: The current request.
        :param sociallogin: The pending SSO login.
        :raises ImmediateHttpResponse: To stop the login with an error page.
        """
        resolve_sso_login(request, sociallogin)

    def is_open_for_signup(
        self, request: HttpRequest, sociallogin: SocialLogin
    ) -> bool:
        """Keep allauth's signup closed; ``resolve_sso_login`` makes accounts.

        :param request: The current request.
        :param sociallogin: The pending SSO login.
        :return: Always False.
        """
        return False

    def is_auto_signup_allowed(
        self, request: HttpRequest, sociallogin: SocialLogin
    ) -> bool:
        """Never let allauth create an account on its own.

        :param request: The current request.
        :param sociallogin: The pending SSO login.
        :return: Always False.
        """
        return False

    def on_authentication_error(
        self,
        request: HttpRequest,
        provider: Provider,
        error: str | None = None,
        exception: Exception | None = None,
        extra_context: dict[str, Any] | None = None,
    ) -> None:
        """Log and audit an SSO sign-in that failed on the IdP side.

        allauth calls this instead of ``pre_social_login`` when the
        callback fails, e.g. a bad client secret or an invalid assertion.
        A sign-in the user cancelled is ignored. Never raises, so the
        error page still renders.

        :param request: The current request.
        :param provider: The allauth provider the sign-in went through.
        :param error: allauth's error code, an ``AuthError`` value.
        :param exception: The exception allauth caught, if any.
        :param extra_context: Extra context for the error template.
        """
        if error == AuthError.CANCELLED:
            return
        try:
            logger.warning(
                "SSO sign-in through %s failed (%s): %r",
                provider.id,
                error,
                exception,
            )
            app = provider.app
            connection = (
                SSOConnection.objects.filter(social_app_id=app.pk).first()
                if app is not None and app.pk is not None
                else None
            )
            # The exception's message can echo IdP responses; keep only
            # its class name.
            detail = error or AuthError.UNKNOWN
            if exception is not None:
                detail += f": {type(exception).__name__}"
            max_length = AuthEvent.detail.field.max_length
            record_auth_event(
                request=request,
                method=AuthMethod.SSO,
                outcome=AuthOutcome.FAILURE,
                connection=connection,
                detail=detail[:max_length],
            )
        except Exception:
            logger.exception("Couldn't record a failed SSO sign-in")

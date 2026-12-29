"""Views for starting single sign-on."""

import time
from functools import wraps
from typing import Any
lazy from collections.abc import Callable

from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.helpers import complete_social_login
from allauth.socialaccount.models import SocialApp, SocialLogin
from allauth.socialaccount.providers.base.constants import AuthProcess
from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csp import csp_override
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from cl.lib.csp import CSP_ALLOWING_FOREIGN_REDIRECT
from cl.lib.ratelimiter import (
    ratelimiter_all_10_per_m,
    ratelimiter_unsafe_10_per_m,
)
from cl.lib.url_utils import (
    get_redirect_or_abort,
    is_safe_url,
    parse_url_with_ada,
)
from cl.sso.flags import sso_enabled
from cl.sso.forms import SSOConsentForm, SSOStartForm
from cl.sso.linking import (
    MAX_CODE_ATTEMPTS,
    PENDING_LINK_KEY,
    PENDING_SIGNUP_KEY,
    SSO_CONSENT_ATTR,
    SSORefusal,
    finish_pending_link,
    refusal_response,
)
from cl.sso.models import SSOConnection
from cl.sso.policy import email_domain, sso_option_for_email

WELL_KNOWN_SUFFIX = "/.well-known/openid-configuration"


def require_sso_enabled(
    view: Callable[..., HttpResponse],
) -> Callable[..., HttpResponse]:
    """Answer 404 from a view while SSO is turned off.

    :param view: An SSO view.
    :return: The view, wrapped.
    """

    @wraps(view)
    def wrapper(
        request: HttpRequest, *args: Any, **kwargs: Any
    ) -> HttpResponse:
        """Raise 404 unless SSO is on, then call the view."""
        if not sso_enabled():
            raise Http404
        return view(request, *args, **kwargs)

    return wrapper


def saml_logout_not_supported(
    request: HttpRequest, organization_slug: str
) -> HttpResponse:
    """Refuse SAML single logout requests.

    Stands in for allauth's SLS view. We never start a SAML logout, and
    allauth's view acts on unsigned logout requests, so anybody could log a
    person out with a crafted link. The URL name stays because allauth
    builds the SP settings with it.

    :param request: The request.
    :param organization_slug: The SAML app's slug, unused.
    :raises Http404: Always.
    """
    raise Http404


# The continue page's form ends up at the organization's IdP.
@csp_override(CSP_ALLOWING_FOREIGN_REDIRECT)
@require_sso_enabled
@never_cache
@ratelimiter_unsafe_10_per_m
def sso_start(request: HttpRequest) -> HttpResponse:
    """Ask for a work address and send the person on to their IdP.

    The identifier-first half of signing in: somebody whose organization
    uses SSO types their address here instead of a password. Whether a
    domain uses SSO isn't secret, so the page says plainly when it doesn't.

    The IdP login has to be started with a POST (SOCIALACCOUNT_LOGIN_ON_GET
    is off), so a found organization gets a one-button page that POSTs to
    its login URL. OIDC IdPs also get the address as a login hint.
    """
    next_url = get_redirect_or_abort(request, "next")
    if request.method == "POST":
        form = SSOStartForm(request.POST)
    else:
        form = SSOStartForm(initial={"email": request.GET.get("email", "")})

    context = {"form": form, "next": next_url, "private": False}
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        if option := sso_option_for_email(email):
            domain, connection = option
            if (login_url := connection.get_login_url(email)) is None:
                return TemplateResponse(
                    request,
                    "sso/error.html",
                    {
                        "reason": "Your organization's single sign-on isn't "
                        "set up correctly yet.",
                        "private": True,
                    },
                    status=503,
                )
            return TemplateResponse(
                request,
                "sso/continue.html",
                {
                    "organization": domain.organization,
                    "login_url": login_url,
                    "next": next_url,
                    "private": False,
                },
            )
        context["no_sso_domain"] = email_domain(email)
    return TemplateResponse(request, "sso/start.html", context)


def normalize_issuer(url: str) -> str:
    """Reduce an OIDC issuer or discovery URL to the bare issuer.

    A connection's ``server_url`` may be stored with or without the
    discovery path or a trailing slash, so compare issuers through this.

    :param url: An issuer URL, or its discovery document's URL.
    :return: The issuer, without the discovery path or a trailing slash.
    """
    return url.strip().removesuffix(WELL_KNOWN_SUFFIX).rstrip("/")


# The IdP may POST here from its own page, which has no CSRF token. Nothing
# changes until the person authenticates at the IdP and the callback checks
# the state this view stores, so there's nothing for CSRF to protect.
# nosemgrep: python.django.security.audit.csrf-exempt.no-csrf-exempt
@csrf_exempt
@require_sso_enabled
@never_cache
@ratelimiter_all_10_per_m
@require_http_methods(["GET", "POST"])
def oidc_initiate_login(
    request: HttpRequest, provider_id: str
) -> HttpResponse:
    """Start an OIDC sign-in the IdP asked for, e.g. from an Okta tile.

    This is the "initiate login URI" of OpenID Connect's third-party
    initiated login (Core §4): the IdP links or posts here with ``iss`` and,
    optionally, ``login_hint`` and ``target_link_uri``. Unlike the POST-only
    login URL, a plain link works here. That's what lets a dashboard tile
    sign people in with one click.

    It's safe to start from a link because it only starts the normal
    authorization code flow against the connection's own issuer, with fresh
    state and PKCE. The person still authenticates at their IdP, and the
    usual linking rules decide which account they get.

    :param request: The request from the IdP's link or form.
    :param provider_id: The OIDC connection's provider ID.
    :return: A redirect to the IdP, or a 400 when ``iss`` isn't the
    connection's issuer.
    :raises Http404: If there's no enabled OIDC connection with that ID.
    """
    connection = get_object_or_404(
        SSOConnection.objects.select_related("social_app"),
        social_app__provider="openid_connect",
        social_app__provider_id=provider_id,
        is_enabled=True,
    )
    params = request.POST if request.method == "POST" else request.GET

    # The spec requires iss so a site that trusts several IdPs knows which
    # one is asking. Refusing a mismatch also keeps a link made for one IdP
    # from starting a login at another.
    issuer = normalize_issuer(connection.social_app.settings["server_url"])
    if normalize_issuer(params.get("iss", "")) != issuer:
        return TemplateResponse(
            request,
            "sso/error.html",
            {
                "reason": "This sign-in link doesn't match your "
                "organization's sign-on settings. Ask your IT team to check "
                "CourtListener's initiate login URI.",
                "private": True,
            },
            status=400,
        )

    next_url = parse_url_with_ada(params.get("target_link_uri", ""))
    if not is_safe_url(next_url, request):
        next_url = settings.LOGIN_REDIRECT_URL

    provider = get_adapter(request).get_provider(request, provider_id)
    auth_params = provider.get_auth_params()
    if login_hint := params.get("login_hint", "").strip():
        auth_params["login_hint"] = login_hint
    return provider.redirect(
        request,
        AuthProcess.LOGIN,
        next_url=next_url,
        auth_params=auth_params,
    )


def link_error(request: HttpRequest, status: int) -> TemplateResponse:
    """Say a link's code has expired or was guessed at too often.

    :param request: The request.
    :param status: The status to answer with.
    :return: The error page.
    """
    return TemplateResponse(
        request,
        "sso/error.html",
        {
            "reason": "Your confirmation code has expired. Sign in again "
            "and we'll send a new one.",
            "private": True,
        },
        status=status,
    )


# The "linked" page's form ends up at the organization's IdP.
@csp_override(CSP_ALLOWING_FOREIGN_REDIRECT)
@require_sso_enabled
@never_cache
@ratelimiter_unsafe_10_per_m
@require_http_methods(["GET", "POST"])
def sso_confirm_link(request: HttpRequest) -> HttpResponse:
    """Ask for the code emailed to an existing account, then link it.

    The SSO identity waiting in this session is what gets linked.

    :param request: The request.
    :return: The code page, the "linked" page, or an error page.
    """
    pending = request.session.get(PENDING_LINK_KEY)
    if not pending or pending["expires_at"] < time.time():
        request.session.pop(PENDING_LINK_KEY, None)
        return link_error(request, 410)
    if request.method == "GET":
        return TemplateResponse(
            request, "sso/confirm_link.html", {"private": True}
        )

    pending["attempts"] += 1
    request.session.modified = True
    if pending["attempts"] > MAX_CODE_ATTEMPTS:
        del request.session[PENDING_LINK_KEY]
        return link_error(request, 429)
    code = request.POST.get("code", "").strip()
    if not check_password(code, pending["code_hash"]):
        return TemplateResponse(
            request,
            "sso/confirm_link.html",
            {"error": "That code doesn't match.", "private": True},
            status=400,
        )

    del request.session[PENDING_LINK_KEY]
    try:
        connection = finish_pending_link(request, pending)
    except SSORefusal as refusal:
        return refusal_response(request, refusal).response
    return TemplateResponse(
        request,
        "sso/link_confirmed.html",
        {
            "organization": connection.organization,
            "login_url": connection.get_login_url(),
            "next": pending["next"],
            "private": True,
        },
    )


def signup_expired(request: HttpRequest) -> TemplateResponse:
    """Say a sign-up waiting for consent has expired or is gone.

    :param request: The request.
    :return: The error page.
    """
    return TemplateResponse(
        request,
        "sso/error.html",
        {
            "reason": "Your sign-in has expired. Please sign in again.",
            "private": True,
        },
        status=410,
    )


# Agreeing finishes the login and redirects to "next". That can be the OAuth
# authorize page, which sends the person straight on to the client's origin if
# the client skips authorization or its request has an error.
@csp_override(CSP_ALLOWING_FOREIGN_REDIRECT)
@require_sso_enabled
@never_cache
@ratelimiter_unsafe_10_per_m
@require_http_methods(["GET", "POST"])
def sso_consent(request: HttpRequest) -> HttpResponse:
    """Ask somebody new to agree to the terms, then make their account.

    Registration asks the same thing (``OptInConsentForm``). On agreement,
    the SSO login parked in this session by ``start_pending_signup`` runs
    again, and goes on to make the account and sign the person in.

    :param request: The request.
    :return: The consent page, the finished login, or an error page.
    """
    pending = request.session.get(PENDING_SIGNUP_KEY)
    if not pending or pending["expires_at"] < time.time():
        request.session.pop(PENDING_SIGNUP_KEY, None)
        return signup_expired(request)
    if request.method == "GET":
        return TemplateResponse(
            request,
            "sso/consent.html",
            {"form": SSOConsentForm(), "private": True},
        )

    form = SSOConsentForm(request.POST)
    if not form.is_valid():
        return TemplateResponse(
            request,
            "sso/consent.html",
            {"form": form, "private": True},
            status=400,
        )

    del request.session[PENDING_SIGNUP_KEY]
    try:
        sociallogin = SocialLogin.deserialize(pending["sociallogin"])
    except ValueError, SocialApp.DoesNotExist:
        # The connection's app was removed while we waited.
        return signup_expired(request)
    setattr(request, SSO_CONSENT_ATTR, True)
    # The same login allauth's callback would have finished, with every
    # check in resolve_sso_login run again.
    return complete_social_login(request, sociallogin)

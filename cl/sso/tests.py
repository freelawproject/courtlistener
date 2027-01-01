import base64
import json
import re
import secrets
import sys
import time
from datetime import timedelta
from io import StringIO
from smtplib import SMTPException
from typing import Any, cast
from unittest import mock
from urllib.parse import parse_qs, urlparse

import jwt
import time_machine
from allauth.account.models import EmailAddress, EmailConfirmation
from allauth.socialaccount.models import (
    SocialAccount,
    SocialApp,
    SocialLogin,
    SocialToken,
)
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import (
    NoReverseMatch,
    URLPattern,
    URLResolver,
    get_resolver,
    reverse,
)
from django.utils import timezone
from django.utils.http import urlencode
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from sentry_sdk.consts import DEFAULT_OPTIONS as SENTRY_DEFAULT_OPTIONS
from sentry_sdk.utils import event_from_exception
from waffle.testutils import override_flag
lazy from django.forms import BaseInlineFormSet
lazy from django.http import HttpResponse

from cl.api.authentication import ReplicaRoutingBasicAuthentication
from cl.api.constants import TIER_3_RATES
from cl.api.models import APIThrottle, ThrottleType
from cl.api.utils import get_all_throttle_overrides
from cl.donate.api_views import MembershipWebhookViewSet
from cl.donate.factories import NeonMembershipFactory
from cl.donate.models import NeonMembershipLevel
from cl.lib.decorators import clear_tiered_cache
from cl.lib.sentry import scrub_sensitive_data
from cl.lib.url_utils import BASE_URL
from cl.sso.adapters import SocialAccountAdapter
from cl.sso.admin import (
    HIDDEN_KEY,
    UNSAVED_KEY,
    OrganizationDomainInline,
    SSOEmailExceptionInline,
    hide_private_key,
)
from cl.sso.events import record_auth_event
from cl.sso.factories import (
    AuthEventFactory,
    OrganizationDomainFactory,
    OrganizationFactory,
    OrganizationMembershipFactory,
    SocialAppFactory,
    SSOConnectionFactory,
)
from cl.sso.linking import asserted_email, get_connection, join_organization
from cl.sso.membership import EffectiveMembership, get_effective_membership
from cl.sso.models import (
    AuthEvent,
    AuthMethod,
    AuthOutcome,
    Enforcement,
    MembershipRole,
    MembershipSource,
    Organization,
    OrganizationDomain,
    OrganizationMembership,
    SSOConnection,
    SSOEmailException,
    get_settings_error,
)
from cl.sso.policy import (
    RequirementReason,
    SSORequirement,
    refusal_message,
    requirement_for_email,
    requirement_for_user,
    requirement_login_url,
)
from cl.sso.sessions import SSO_AUTHENTICATED_AT_KEY, SSO_ORGANIZATION_KEY
from cl.sso.throttles import sync_user_throttles
from cl.tests.cases import SimpleTestCase, TestCase
from cl.users.factories import UserFactory, UserProfileWithParentsFactory
from cl.users.forms import (
    CustomPasswordResetForm,
    PasswordConfirmForm,
    UserCreationFormExtended,
    UserForm,
)
from cl.users.utils import delete_user_assets

ISSUER = "https://idp.acme.test"
CLIENT_ID = "courtlistener-test-client"
DOMAIN = "acme.test"


def _allauth_routes(
    patterns: list[URLPattern | URLResolver], prefix: str = ""
) -> dict[str, str]:
    """Map the name of every routed allauth view to its URL pattern.

    :param patterns: URL patterns to walk, recursing into includes.
    :param prefix: The pattern text of the enclosing includes.
    :return: {url name: full pattern} for views defined in allauth.
    """
    routes = {}
    for p in patterns:
        if isinstance(p, URLResolver):
            routes.update(
                _allauth_routes(p.url_patterns, prefix + str(p.pattern))
            )
            continue
        if p.callback.__module__.startswith("allauth."):
            routes[p.name or "<unnamed>"] = prefix + str(p.pattern)
    return routes


class AllauthRoutingTest(SimpleTestCase):
    """allauth must only add SSO URLs, never a second way to sign in."""

    def test_only_sso_views_are_routed(self) -> None:
        """Are allauth's password login, signup and reset pages unrouted?

        allauth.urls would mount those pages without CourtListener's rate
        limits and confirmed-email gate, so only these views may be routed.
        """
        routes = _allauth_routes(get_resolver().url_patterns)
        self.assertEqual(
            set(routes),
            {
                "socialaccount_login_cancelled",
                "socialaccount_login_error",
                "openid_connect_login",
                "openid_connect_callback",
                "saml_acs",
                "saml_finish_acs",
                "saml_metadata",
                "saml_login",
            },
            msg=f"Unexpected allauth routes: {routes}",
        )

    def test_local_account_url_names_do_not_resolve(self) -> None:
        """Do allauth's local-account URL names fail to reverse?"""
        for name in (
            "account_signup",
            "account_email",
            "account_reset_password",
            "account_change_password",
            "account_set_password",
            "account_reauthenticate",
            "account_logout",
            "socialaccount_signup",
            "socialaccount_connections",
        ):
            with self.subTest(name=name), self.assertRaises(NoReverseMatch):
                reverse(name)

    def test_password_logins_use_only_courtlistener_backend(self) -> None:
        """Is EmailOrUsernameModelBackend still the only auth backend?

        allauth's adapter falls back to the first backend with get_user()
        when its own isn't listed, so SSO sessions don't need it, and leaving
        it out keeps it from checking passwords too.
        """
        self.assertEqual(
            settings.AUTHENTICATION_BACKENDS,
            ["cl.lib.AuthenticationBackend.EmailOrUsernameModelBackend"],
        )


class SAMLLogoutTest(TestCase):
    """The SAML logout URL, which renders a 404 page that reads the DB."""

    def test_saml_logout_is_refused(self) -> None:
        """Does the SAML logout URL refuse requests but still reverse?"""
        url = reverse("saml_sls", kwargs={"organization_slug": "acme"})
        for method in ("get", "post"):
            with self.subTest(method=method):
                r = getattr(self.client, method)(url)
                self.assertEqual(r.status_code, 404)


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class SSORateLimitTest(TestCase):
    """The unauthenticated SSO URLs are rate limited."""

    def test_sso_urls_are_rate_limited(self) -> None:
        """Do the IdP-facing URLs refuse requests over the limit?

        Limits are off under test, so this pretends every request is over.
        """
        for method, name, kwargs in (
            ("get", "sso_oidc_initiate", {"provider_id": "acme"}),
            ("post", "openid_connect_login", {"provider_id": "acme"}),
            ("get", "openid_connect_callback", {"provider_id": "acme"}),
            ("post", "saml_login", {"organization_slug": "acme"}),
            ("post", "saml_acs", {"organization_slug": "acme"}),
            ("post", "saml_finish_acs", {"organization_slug": "acme"}),
            ("get", "saml_metadata", {"organization_slug": "acme"}),
        ):
            with (
                self.subTest(name=name),
                mock.patch(
                    "django_ratelimit.decorators.is_ratelimited",
                    return_value=True,
                ),
            ):
                r = getattr(self.client, method)(reverse(name, kwargs=kwargs))
                self.assertEqual(r.status_code, 429)


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class AllauthAliasTest(TestCase):
    """The allauth URL names its SSO flow redirects to."""

    def test_account_login_redirects_to_sign_in(self) -> None:
        """Does allauth's login URL name lead to CourtListener's sign-in?"""
        r = self.client.get(reverse("account_login"), {"next": "/alerts/"})
        self.assertRedirects(
            r,
            f"{reverse('sign-in')}?next=/alerts/",
            fetch_redirect_response=False,
        )

    def test_account_middleware_leaves_404s_alone(self) -> None:
        """Does a 404 under /sso/ stay a 404 instead of redirecting?"""
        r = self.client.get(f"{reverse('sso_start')}no-such-page/")
        self.assertEqual(r.status_code, 404)


class FakeResponse:
    """The parts of requests.Response that allauth reads."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.text = json.dumps(data)
        self.content = self.text.encode()

    def json(self) -> dict[str, Any]:
        """Return the JSON body."""
        return self._data

    def raise_for_status(self) -> None:
        """Never raise; every fake response succeeds."""


class FakeIdP:
    """A stand-in for an organization's OIDC identity provider.

    Replaces the requests session allauth uses for discovery, the token
    exchange and userinfo, so a whole login runs without the network.
    """

    def __init__(self, sub: str, email: str) -> None:
        self.sub = sub
        self.email = email
        self.token_requests: list[dict[str, Any]] = []

    def __enter__(self) -> FakeIdP:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """Serve the discovery document and the userinfo endpoint."""
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return FakeResponse(
                {
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "userinfo_endpoint": f"{ISSUER}/userinfo",
                    "jwks_uri": f"{ISSUER}/jwks",
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_post"
                    ],
                }
            )
        if url == f"{ISSUER}/userinfo":
            return FakeResponse(
                {
                    "sub": self.sub,
                    "email": self.email,
                    "email_verified": True,
                    "given_name": "Ada",
                    "family_name": "Lovelace",
                }
            )
        raise AssertionError(f"Unexpected GET to {url}")

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        """Serve the token endpoint, recording what was sent to it."""
        if url != f"{ISSUER}/token":
            raise AssertionError(f"Unexpected {method} to {url}")
        self.token_requests.append(kwargs.get("data") or {})
        now = int(time.time())
        # allauth skips the signature check for an id_token it fetched
        # directly over TLS (as the OIDC spec allows), so the key is unused.
        id_token = jwt.encode(
            {
                "iss": ISSUER,
                "aud": CLIENT_ID,
                "sub": self.sub,
                "email": self.email,
                "iat": now,
                "exp": now + 300,
            },
            secrets.token_hex(32),
            algorithm="HS256",
        )
        return FakeResponse(
            {
                "access_token": "fake-access-token",
                "token_type": "Bearer",
                "expires_in": 300,
                "id_token": id_token,
            }
        )


class SSOFixtureMixin:
    """An organization with a verified domain and an OIDC connection."""

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        self.org = OrganizationFactory.create(
            name="Acme Law", slug="acme", session_max_age=3600
        )
        self.domain = OrganizationDomainFactory.create(
            organization=self.org, domain=DOMAIN
        )
        self.app = SocialAppFactory.create(
            provider_id="acme",
            client_id=CLIENT_ID,
            settings={"server_url": ISSUER},
        )
        self.connection = SSOConnectionFactory.create(
            organization=self.org, social_app=self.app
        )

    def require_sso(self) -> None:
        """Switch the organization's domain to required enforcement."""
        self.domain.enforcement = Enforcement.REQUIRED
        self.domain.save()


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class OIDCLoginTest(SSOFixtureMixin, TestCase):
    """End-to-end OIDC logins against a fake IdP."""

    def setUp(self) -> None:
        super().setUp()
        neon = mock.patch("cl.sso.linking.create_neon_account")
        self.create_neon_account = neon.start()
        self.addCleanup(neon.stop)
        neon = mock.patch("cl.sso.linking.update_neon_account")
        self.update_neon_account = neon.start()
        self.addCleanup(neon.stop)

    def _log_in_via_idp(
        self, idp: FakeIdP, next_url: str = "/alerts/"
    ) -> HttpResponse:
        """Run the browser side of an OIDC login and return the callback.

        On-commit callbacks (emails, throttle syncs) run as they would in
        production.

        :param idp: The fake IdP that answers allauth's back-channel calls.
        :param next_url: Where the person asked to end up.
        :return: The response from the OIDC callback view.
        """
        with (
            mock.patch.object(
                SocialAccountAdapter, "get_requests_session", return_value=idp
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            r = self.client.post(
                self.connection.get_login_url(), {"next": next_url}
            )
            self.assertEqual(r.status_code, 302)
            authorize = urlparse(r["Location"])
            self.assertEqual(
                f"{authorize.scheme}://{authorize.netloc}{authorize.path}",
                f"{ISSUER}/authorize",
            )
            query = parse_qs(authorize.query)
            self.assertEqual(query["client_id"], [CLIENT_ID])
            self.assertEqual(query["code_challenge_method"], ["S256"])
            return self.client.get(
                reverse(
                    "openid_connect_callback", kwargs={"provider_id": "acme"}
                ),
                {"code": "auth-code", "state": query["state"][0]},
            )

    def _confirmed_user(self, **kwargs: Any) -> User:
        """Make a confirmed account on the organization's domain."""
        kwargs.setdefault("user__email", f"ada@{DOMAIN}")
        return UserProfileWithParentsFactory.create(**kwargs).user

    def _link(self, user: User, uid: str = "s-1") -> None:
        """Link ``user`` to an identity at the fake IdP."""
        SocialAccount.objects.create(user=user, provider="acme", uid=uid)

    def _enter_code(self, code: str | None = None) -> HttpResponse:
        """Post the emailed link code, or ``code`` if given."""
        if code is None:
            code = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("sso_confirm_link"), {"code": code}
            )

    def _consent(self) -> HttpResponse:
        """Agree to the terms on the consent page."""
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("sso_consent"), {"consent": "on"})

    def assertSignedInAs(self, user: User) -> None:
        """Assert the test client's session belongs to ``user``."""
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

    def assertNotSignedIn(self) -> None:
        """Assert the test client has no signed-in session."""
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_linked_identity_signs_in(self) -> None:
        """Does an IdP identity linked to an account sign that account in?"""
        user = self._confirmed_user()
        SocialAccount.objects.create(
            user=user, provider="acme", uid="acme-subject-1"
        )
        idp = FakeIdP(sub="acme-subject-1", email=user.email)

        r = self._log_in_via_idp(idp)

        self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
        self.assertSignedInAs(user)
        # The session belongs to CourtListener's backend, which restores it
        # on later requests.
        self.assertEqual(
            self.client.session["_auth_user_backend"],
            "cl.lib.AuthenticationBackend.EmailOrUsernameModelBackend",
        )
        self.assertIn("code_verifier", idp.token_requests[0])
        self.assertEqual(
            self.client.session[SSO_ORGANIZATION_KEY], self.org.pk
        )
        self.assertAlmostEqual(
            self.client.session.get_expiry_age(), 3600, delta=5
        )
        self.assertTrue(
            AuthEvent.objects.filter(
                user=user,
                method=AuthMethod.SSO,
                outcome=AuthOutcome.SUCCESS,
                connection=self.connection,
            ).exists()
        )
        # Already linked, so no "your account is now linked" email.
        self.assertEqual(len(mail.outbox), 0)

    def test_confirmed_account_is_linked(self) -> None:
        """Is a new identity linked to the account at its address?

        Only once the code emailed to that account is entered.
        """
        user = self._confirmed_user()
        idp = FakeIdP(sub="s-1", email=user.email)

        r = self._log_in_via_idp(idp)

        self.assertRedirects(
            r, reverse("sso_confirm_link"), fetch_redirect_response=False
        )
        self.assertNotSignedIn()
        self.assertFalse(SocialAccount.objects.exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])

        r = self._enter_code()

        self.assertContains(r, "Continue to Acme Law")
        self.assertContains(r, 'value="/alerts/"')
        self.assertTrue(
            SocialAccount.objects.filter(
                user=user, provider="acme", uid="s-1"
            ).exists()
        )
        self.assertTrue(
            AuthEvent.objects.filter(
                user=user, outcome=AuthOutcome.LINKED
            ).exists()
        )
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Acme Law", mail.outbox[1].subject)

        r = self._log_in_via_idp(idp)

        self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
        self.assertSignedInAs(user)
        membership = OrganizationMembership.objects.get(user=user)
        self.assertEqual(membership.source, MembershipSource.SSO)
        self.assertTrue(membership.has_seat)

    def test_link_code_stays_in_its_browser(self) -> None:
        """Does the code do nothing in a browser that didn't start the link?

        The account's owner reads the code, not whoever set their IdP to
        send the owner's address.
        """
        user = self._confirmed_user()
        self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))
        code = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()

        self.client.logout()
        r = self._enter_code(code)

        self.assertEqual(r.status_code, 410)
        self.assertFalse(SocialAccount.objects.exists())

    def test_wrong_link_codes(self) -> None:
        """Is a wrong code refused, and the link dropped after five?"""
        user = self._confirmed_user()
        self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        for _ in range(5):
            self.assertEqual(self._enter_code("000000x").status_code, 400)
        self.assertEqual(self._enter_code().status_code, 429)
        self.assertEqual(self._enter_code().status_code, 410)
        self.assertFalse(SocialAccount.objects.exists())

    def test_link_code_expires(self) -> None:
        """Is a code refused after 15 minutes?"""
        user = self._confirmed_user()
        with time_machine.travel(timezone.now(), tick=False) as traveller:
            self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))
            traveller.shift(timedelta(minutes=16))
            r = self._enter_code()

        self.assertEqual(r.status_code, 410)
        self.assertFalse(SocialAccount.objects.exists())

    def test_link_refused_if_linked_meanwhile(self) -> None:
        """Is the link refused if the account was linked while we waited?"""
        user = self._confirmed_user()
        self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))
        self._link(user, uid="s-2")

        r = self._enter_code()

        self.assertEqual(r.status_code, 403)
        self.assertFalse(SocialAccount.objects.filter(uid="s-1").exists())

    def test_link_code_mail_failure(self) -> None:
        """Does a failed code email show an error and park nothing?"""
        user = self._confirmed_user()
        with (
            mock.patch(
                "cl.sso.linking.send_mail", side_effect=SMTPException("down")
            ),
            mock.patch("cl.sso.linking.logger") as logger,
        ):
            r = self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        self.assertEqual(r.status_code, 503)
        logger.exception.assert_called_once()
        self.assertEqual(self._enter_code("123456").status_code, 410)

    def test_session_end_is_fixed_at_sign_in(self) -> None:
        """Does activity after an SSO sign-in leave the session's end alone?"""
        user = self._confirmed_user()
        self._link(user)
        with time_machine.travel(timezone.now(), tick=False) as traveller:
            self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))
            expires = self.client.session.get_expiry_date()
            traveller.shift(timedelta(seconds=1000))
            self.client.get(reverse("show_results"))
            self.assertEqual(self.client.session.get_expiry_date(), expires)

    def test_seat_grants_api_throttles(self) -> None:
        """Does getting a seat give the organization's API rates?"""
        user = self._confirmed_user()
        self._link(user)

        self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        self.assertTrue(
            APIThrottle.objects.filter(
                user=user, source=APIThrottle.Source.MEMBERSHIP
            ).exists()
        )
        clear_tiered_cache()
        self.assertIn(
            user.username, get_all_throttle_overrides(ThrottleType.API)
        )

    def test_new_person_gets_an_account(self) -> None:
        """Does somebody new to CourtListener get a confirmed account?

        Only once they agree to the terms registration asks for.
        """
        r = self._log_in_via_idp(FakeIdP(sub="s-1", email=f"new@{DOMAIN}"))

        self.assertRedirects(
            r, reverse("sso_consent"), fetch_redirect_response=False
        )
        self.assertNotSignedIn()
        self.assertFalse(User.objects.filter(email=f"new@{DOMAIN}").exists())
        r = self.client.get(reverse("sso_consent"))
        self.assertContains(r, "Terms of Service")
        self.assertContains(r, 'name="robots" content="noindex')

        r = self._consent()

        self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
        user = User.objects.get(email=f"new@{DOMAIN}")
        self.assertSignedInAs(user)
        self.assertEqual(user.username, "new")
        self.assertFalse(user.has_usable_password())
        self.assertTrue(user.profile.email_confirmed)
        self.assertEqual(user.first_name, "Ada")
        self.assertTrue(
            AuthEvent.objects.filter(
                user=user, outcome=AuthOutcome.CREATED
            ).exists()
        )
        self.assertTrue(
            OrganizationMembership.objects.filter(
                user=user, organization=self.org
            ).exists()
        )

    def test_stub_account_is_upgraded(self) -> None:
        """Is a donor's stub account turned into the SSO account?"""
        stub = UserProfileWithParentsFactory.create(
            stub_account=True,
            email_confirmed=False,
            neon_account_id="n-1",
            user__email=f"donor@{DOMAIN}",
        ).user
        users_before = User.objects.count()

        r = self._log_in_via_idp(FakeIdP(sub="s-1", email=stub.email))
        # Stubs never agreed to the terms, so they're asked first.
        self.assertRedirects(
            r, reverse("sso_consent"), fetch_redirect_response=False
        )
        self.assertEqual(len(mail.outbox), 0)
        r = self._consent()
        self.assertRedirects(
            r, reverse("sso_confirm_link"), fetch_redirect_response=False
        )
        stub.refresh_from_db()
        self.assertTrue(stub.profile.stub_account)

        with override_settings(DEVELOPMENT=False):
            self._enter_code()

        self.assertEqual(User.objects.count(), users_before)
        stub.refresh_from_db()
        self.assertTrue(stub.is_active)
        self.assertFalse(stub.profile.stub_account)
        self.assertTrue(stub.profile.email_confirmed)
        self.assertEqual(stub.first_name, "Ada")
        self.assertTrue(SocialAccount.objects.filter(user=stub).exists())
        self.assertTrue(
            AuthEvent.objects.filter(
                user=stub, outcome=AuthOutcome.CREATED
            ).exists()
        )
        self.update_neon_account.delay.assert_called_once_with(stub.pk)

    def test_no_account_without_consent(self) -> None:
        """Is the account held back until the box is ticked?"""
        self._log_in_via_idp(FakeIdP(sub="s-1", email=f"new@{DOMAIN}"))

        r = self.client.post(reverse("sso_consent"), {})

        self.assertContains(r, "you must agree", status_code=400)
        self.assertFalse(User.objects.filter(email=f"new@{DOMAIN}").exists())
        self.assertNotSignedIn()
        self.assertRedirects(
            self._consent(), "/alerts/", fetch_redirect_response=False
        )

    def test_consent_expires(self) -> None:
        """Is a sign-up waiting for consent dropped after 15 minutes?"""
        with time_machine.travel(timezone.now(), tick=False) as traveller:
            self._log_in_via_idp(FakeIdP(sub="s-1", email=f"new@{DOMAIN}"))
            traveller.shift(timedelta(minutes=16))
            r = self._consent()

        self.assertEqual(r.status_code, 410)
        self.assertEqual(
            self.client.get(reverse("sso_consent")).status_code, 410
        )
        self.assertFalse(User.objects.filter(email=f"new@{DOMAIN}").exists())

    @override_settings(DEVELOPMENT=False)
    def test_confirmed_by_idp_syncs_neon(self) -> None:
        """Is a linked account whose address the IdP confirms sent to Neon?"""
        user = self._confirmed_user(email_confirmed=False)
        self._link(user)

        self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        user.profile.refresh_from_db()
        self.assertTrue(user.profile.email_confirmed)
        self.create_neon_account.delay.assert_called_once_with(user.pk)

    def test_deleted_account_is_not_reused(self) -> None:
        """Does somebody given a departed person's address get a new account?

        Deleting an account leaves an inactive stub that keeps the address
        and its old IdP link.
        """
        deleted = UserProfileWithParentsFactory.create(
            stub_account=True,
            email_confirmed=False,
            user__email=f"ada@{DOMAIN}",
            user__is_active=False,
        ).user
        SocialAccount.objects.create(user=deleted, provider="acme", uid="s-1")

        self._log_in_via_idp(FakeIdP(sub="s-2", email=deleted.email))
        r = self._consent()

        self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
        new_user = SocialAccount.objects.get(uid="s-2").user
        self.assertNotEqual(new_user.pk, deleted.pk)
        self.assertSignedInAs(new_user)
        deleted.refresh_from_db()
        self.assertFalse(deleted.is_active)

    def test_linked_stub_is_refused(self) -> None:
        """Is a stub already linked to another identity at the IdP refused?"""
        stub = UserProfileWithParentsFactory.create(
            stub_account=True, user__email=f"donor@{DOMAIN}"
        ).user
        SocialAccount.objects.create(user=stub, provider="acme", uid="s-1")

        r = self._log_in_via_idp(FakeIdP(sub="s-2", email=stub.email))

        self.assertEqual(r.status_code, 403)
        self.assertNotSignedIn()
        self.assertFalse(SocialAccount.objects.filter(uid="s-2").exists())

    def test_unverified_domain_is_refused(self) -> None:
        """Is an identity whose address isn't on a verified domain refused?

        Otherwise any IdP could claim anybody's address.
        """
        victim = self._confirmed_user(user__email="victim@elsewhere.test")

        r = self._log_in_via_idp(FakeIdP(sub="s-1", email=victim.email))

        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "verified domains", status_code=403)
        self.assertNotSignedIn()
        self.assertFalse(SocialAccount.objects.exists())
        self.assertTrue(
            AuthEvent.objects.filter(
                method=AuthMethod.SSO, outcome=AuthOutcome.REFUSED
            ).exists()
        )

    def test_unverified_domain_record_is_refused(self) -> None:
        """Is a domain that hasn't been verified refused too?"""
        self.domain.verified_at = None
        self.domain.save()
        user = self._confirmed_user()

        r = self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        self.assertEqual(r.status_code, 403)
        self.assertFalse(SocialAccount.objects.exists())

    def test_account_linked_to_another_subject_is_refused(self) -> None:
        """Is a reused address kept away from the previous holder's account?"""
        user = self._confirmed_user()
        SocialAccount.objects.create(
            user=user, provider="acme", uid="former-employee"
        )

        r = self._log_in_via_idp(FakeIdP(sub="new-hire", email=user.email))

        self.assertEqual(r.status_code, 403)
        self.assertNotSignedIn()
        self.assertFalse(SocialAccount.objects.filter(uid="new-hire").exists())

    def test_unconfirmed_accounts_are_not_linked(self) -> None:
        """Does an unconfirmed account at the address get passed over?

        It may have been planted by somebody else, so a new account is made
        and support is told about the duplicate.
        """
        planted = UserProfileWithParentsFactory.create(
            email_confirmed=False, user__email=f"ada@{DOMAIN}"
        ).user

        self._log_in_via_idp(FakeIdP(sub="s-1", email=planted.email))
        r = self._consent()

        self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
        new_user = SocialAccount.objects.get(uid="s-1").user
        self.assertNotEqual(new_user.pk, planted.pk)
        self.assertSignedInAs(new_user)
        self.assertTrue(
            AuthEvent.objects.filter(outcome=AuthOutcome.FLAGGED).exists()
        )
        self.assertTrue(
            any("duplicate accounts" in m.subject for m in mail.outbox)
        )

    def test_duplicate_confirmed_accounts_are_flagged(self) -> None:
        """Is the most recently used account linked, and support told?"""
        older = self._confirmed_user(
            user__last_login=timezone.now() - timedelta(days=30)
        )
        newer = self._confirmed_user(user__last_login=timezone.now())

        self._log_in_via_idp(FakeIdP(sub="s-1", email=older.email))
        self.assertEqual(mail.outbox[-1].to, [newer.email])
        self._enter_code()

        self.assertEqual(SocialAccount.objects.get(uid="s-1").user, newer)
        self.assertTrue(
            AuthEvent.objects.filter(
                user=newer, outcome=AuthOutcome.FLAGGED
            ).exists()
        )

    def test_seat_limit(self) -> None:
        """Does somebody past the seat limit join without benefits?"""
        self.org.seat_limit = 1
        self.org.save()
        OrganizationMembershipFactory.create(organization=self.org)
        user = self._confirmed_user()
        self._link(user)

        r = self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
        membership = OrganizationMembership.objects.get(user=user)
        self.assertFalse(membership.has_seat)
        self.assertIsNone(get_effective_membership(user))
        notice = next(m for m in mail.outbox if "seat" in m.subject.lower())
        self.assertIn(f"{reverse('contact')}?issue_type=support", notice.body)

    def test_mail_failure_does_not_fail_the_sign_in(self) -> None:
        """Does a first SSO sign-in still work when mail can't be sent?"""
        error = SMTPException("SES is down")
        user = self._confirmed_user()
        self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))
        with (
            self.subTest("linked email"),
            mock.patch("cl.sso.linking.send_mail", side_effect=error),
        ):
            r = self._enter_code()
            self.assertContains(r, "Continue to Acme Law")
            self.assertTrue(SocialAccount.objects.filter(user=user).exists())

        self.org.seat_limit = 1
        self.org.save()
        with (
            self.subTest("seat limit notice"),
            mock.patch("cl.sso.linking.mail_managers", side_effect=error),
        ):
            user = self._confirmed_user(user__email=f"bob@{DOMAIN}")
            self._link(user, uid="s-2")
            r = self._log_in_via_idp(FakeIdP(sub="s-2", email=user.email))
            self.assertRedirects(r, "/alerts/", fetch_redirect_response=False)
            self.assertSignedInAs(user)

    def test_seat_check_locks_the_organization(self) -> None:
        """Is the organization locked while a limited seat is handed out?"""
        self.org.seat_limit = 1
        self.org.save()
        user = self._confirmed_user()

        with CaptureQueriesContext(connection) as queries:
            membership = join_organization(user, self.org)

        self.assertTrue(membership.has_seat)
        self.assertTrue(any("FOR UPDATE" in q["sql"] for q in queries))

    def test_seat_is_rechecked_after_the_lock(self) -> None:
        """Is a seat granted by a simultaneous sign-in kept?"""
        self.org.seat_limit = 1
        self.org.save()
        user = self._confirmed_user()
        OrganizationMembershipFactory.create(
            organization=self.org, user=user, has_seat=True
        )
        stale = OrganizationMembership.objects.get(user=user)
        stale.has_seat = False

        with mock.patch.object(
            OrganizationMembership.objects,
            "get_or_create",
            return_value=(stale, False),
        ):
            join_organization(user, self.org)

        self.assertTrue(OrganizationMembership.objects.get(user=user).has_seat)

    def test_inactive_linked_account_is_refused(self) -> None:
        """Is a deactivated account kept out even with a linked identity?"""
        user = self._confirmed_user(user__is_active=False)
        SocialAccount.objects.create(
            user=user, provider="acme", uid="acme-subject-3"
        )

        r = self._log_in_via_idp(
            FakeIdP(sub="acme-subject-3", email=user.email)
        )

        self.assertEqual(r.status_code, 403)
        self.assertNotSignedIn()

    def test_disabled_connection_is_refused(self) -> None:
        """Does switching a connection off stop its logins?"""
        user = self._confirmed_user()
        SocialAccount.objects.create(user=user, provider="acme", uid="s-1")
        self.connection.is_enabled = False
        self.connection.save()

        r = self._log_in_via_idp(FakeIdP(sub="s-1", email=user.email))

        self.assertEqual(r.status_code, 403)
        self.assertNotSignedIn()


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class AuthenticationErrorTest(SSOFixtureMixin, TestCase):
    """IdP-side failures that allauth hands to ``on_authentication_error``."""

    def setUp(self) -> None:
        super().setUp()
        self.request = RequestFactory().get(
            "/", headers={"cloudfront-viewer-address": "203.0.113.9:443"}
        )
        self.adapter = SocialAccountAdapter()

    def test_failure_is_recorded(self) -> None:
        """Does a failed callback leave a failure row and a warning?"""
        provider = self.app.get_provider(self.request)

        with mock.patch("cl.sso.adapters.logger") as logger:
            self.adapter.on_authentication_error(
                self.request,
                provider,
                error="unknown",
                exception=ValueError("token=secret-value"),
            )

        logger.warning.assert_called_once()

        event = AuthEvent.objects.get()
        self.assertEqual(event.method, AuthMethod.SSO)
        self.assertEqual(event.outcome, AuthOutcome.FAILURE)
        self.assertEqual(event.connection, self.connection)
        self.assertEqual(event.ip_address, "203.0.113.9")
        self.assertEqual(event.detail, "unknown: ValueError")

    def test_app_without_connection(self) -> None:
        """Is the failure still recorded when the app has no connection?"""
        app = SocialAppFactory.create(provider_id="orphan")
        provider = app.get_provider(self.request)

        with mock.patch("cl.sso.adapters.logger") as logger:
            self.adapter.on_authentication_error(
                self.request, provider, error="denied"
            )

        logger.warning.assert_called_once()

        event = AuthEvent.objects.get()
        self.assertIsNone(event.connection)
        self.assertEqual(event.detail, "denied")

    def test_cancelled_is_ignored(self) -> None:
        """Does closing the IdP tab write nothing?"""
        provider = self.app.get_provider(self.request)

        self.adapter.on_authentication_error(
            self.request, provider, error="cancelled"
        )

        self.assertFalse(AuthEvent.objects.exists())

    def test_recording_failure_does_not_raise(self) -> None:
        """Does a failure to record still let the error page render?"""
        provider = self.app.get_provider(self.request)

        with (
            mock.patch(
                "cl.sso.adapters.record_auth_event",
                side_effect=RuntimeError("db down"),
            ),
            mock.patch("cl.sso.adapters.logger") as logger,
        ):
            self.adapter.on_authentication_error(
                self.request, provider, error="unknown"
            )

        logger.exception.assert_called_once()


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class SAMLEmailTest(TestCase):
    """The address a SAML response carries."""

    def test_saml_address_reaches_the_login(self) -> None:
        """Is the IdP's address found in an attribute or the NameID?

        allauth's SAML provider has no ``extract_email_addresses``. The
        address only reaches ``email_addresses`` because allauth moves the
        mapped ``email`` field there, which must keep working with
        ACCOUNT_USER_MODEL_EMAIL_FIELD set to None.
        """
        app = SocialAppFactory.create(
            provider="saml", provider_id="acme-saml", client_id="acme"
        )
        provider = app.get_provider(RequestFactory().get("/"))
        email_attribute = "urn:oid:0.9.2342.19200300.100.1.3"
        email_format = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
        for label, attributes, nameid_format in (
            ("attribute", {email_attribute: ["Ada@Acme.test"]}, "persistent"),
            ("NameID", {}, email_format),
        ):
            with self.subTest(label):
                response = mock.Mock()
                response.get_attributes.return_value = attributes
                response.get_nameid.return_value = "Ada@Acme.test"
                response.get_nameid_format.return_value = nameid_format

                sociallogin = provider.sociallogin_from_response(
                    RequestFactory().get("/"), response
                )

                self.assertEqual(asserted_email(sociallogin), "ada@acme.test")


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class EffectiveMembershipTest(TestCase):
    """Which membership's benefits a person gets."""

    def setUp(self) -> None:
        self.user = UserProfileWithParentsFactory.create().user
        self.org = OrganizationFactory.create(
            membership_level=NeonMembershipLevel.TIER_3
        )

    def test_free_user_has_none(self) -> None:
        """Does somebody with no membership get nothing?"""
        self.assertIsNone(get_effective_membership(self.user))
        self.assertFalse(self.user.profile.is_member)

    def test_organization_seat_counts(self) -> None:
        """Does a seat give the organization's level?"""
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        membership = get_effective_membership(self.user)
        self.assertIsNotNone(membership)
        membership = cast("EffectiveMembership", membership)
        self.assertEqual(membership.level, NeonMembershipLevel.TIER_3)
        self.assertTrue(membership.is_organization)
        self.assertEqual(membership.neon_id, "")
        self.assertEqual(membership.level_display, "CL Membership - Tier 3")
        self.assertTrue(self.user.profile.is_member)

    def test_membership_without_seat_does_not_count(self) -> None:
        """Does joining without a seat give nothing?"""
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user, has_seat=False
        )
        self.assertIsNone(get_effective_membership(self.user))

    def test_neon_deletion_keeps_organization_rates(self) -> None:
        """Does losing a Neon membership fall back to the org's API rates?"""
        NeonMembershipFactory.create(
            user=self.user, level=NeonMembershipLevel.TIER_1, neon_id="99"
        )
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        sync_user_throttles(self.user)

        MembershipWebhookViewSet._handle_membership_deletion(
            {"data": {"membership": {"membershipId": "99"}}}
        )

        self.assertTrue(
            APIThrottle.objects.filter(
                user=self.user, source=APIThrottle.Source.MEMBERSHIP
            ).exists()
        )

    def test_failed_payment_uses_organization_rates(self) -> None:
        """Does a failed personal payment fall back to the org's API rates?"""
        NeonMembershipFactory.create(
            user=self.user, level=NeonMembershipLevel.TIER_1, neon_id="99"
        )
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        term_end = (timezone.now() + timedelta(days=30)).date().isoformat()

        MembershipWebhookViewSet()._handle_membership_update(
            {
                "data": {
                    "membership": {
                        "membershipId": "99",
                        "membershipName": "CL Membership - Tier 1",
                        "accountId": "1",
                        "termEndDate": term_end,
                        "status": "SUCCEEDED",
                        "payments": [{"paymentStatus": "Failed"}],
                    }
                }
            }
        )

        clear_tiered_cache()
        self.assertEqual(
            sorted(
                get_all_throttle_overrides(ThrottleType.API)[
                    self.user.username
                ]
            ),
            sorted(TIER_3_RATES),
        )

    def test_settings_names_the_source_of_benefits(self) -> None:
        """Is the organization named as the source only when it is one?"""
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        self.client.force_login(self.user)
        benefits = "Your membership benefits come from"

        r = self.client.get(reverse("view_settings"))
        self.assertContains(r, benefits)

        NeonMembershipFactory.create(
            user=self.user, level=NeonMembershipLevel.TIER_1
        )
        r = self.client.get(reverse("view_settings"))
        self.assertContains(r, "single sign-on")
        self.assertNotContains(r, benefits)

    def test_own_membership_wins(self) -> None:
        """Does a person's own Neon membership beat their organization's?"""
        NeonMembershipFactory.create(
            user=self.user, level=NeonMembershipLevel.TIER_1, neon_id="99"
        )
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        membership = get_effective_membership(self.user)
        self.assertIsNotNone(membership)
        membership = cast("EffectiveMembership", membership)
        self.assertEqual(membership.level, NeonMembershipLevel.TIER_1)
        self.assertFalse(membership.is_organization)
        self.assertEqual(membership.neon_id, "99")

    def test_terminated_organization(self) -> None:
        """Do benefits last through the grace period, then stop?"""
        with time_machine.travel("2026-03-01 12:00:00-05:00", tick=False):
            self.org.termination_date = timezone.now()
            self.org.save()
            OrganizationMembershipFactory.create(
                organization=self.org, user=self.user
            )
            self.assertIsNotNone(get_effective_membership(self.user))
        with time_machine.travel("2026-06-01 12:00:00-05:00", tick=False):
            self.org.refresh_from_db()
            self.assertFalse(self.org.is_active)
            self.assertIsNone(get_effective_membership(self.user))

    def test_removing_membership_clears_throttles(self) -> None:
        """Does deleting an organization membership drop its API rates?"""
        membership = OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        sync_user_throttles(self.user)
        self.assertTrue(APIThrottle.objects.filter(user=self.user).exists())

        membership.delete()

        self.assertFalse(
            APIThrottle.objects.filter(
                user=self.user, source=APIThrottle.Source.MEMBERSHIP
            ).exists()
        )

    def test_deleting_the_account_skips_the_sync(self) -> None:
        """Is nothing synced when the membership goes with its account?"""
        other = UserProfileWithParentsFactory.create().user
        for user in (self.user, other):
            OrganizationMembershipFactory.create(
                organization=self.org, user=user
            )

        with mock.patch("cl.sso.signals.sync_user_throttles") as sync:
            self.user.delete()
            User.objects.filter(pk=other.pk).delete()

        sync.assert_not_called()

    def test_unmapped_level_clears_throttles(self) -> None:
        """Does a level without API rates drop the old level's rates?"""
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        sync_user_throttles(self.user)
        self.assertTrue(APIThrottle.objects.filter(user=self.user).exists())

        self.org.membership_level = NeonMembershipLevel.BASIC
        self.org.save()
        sync_user_throttles(self.user)

        self.assertFalse(
            APIThrottle.objects.filter(
                user=self.user, source=APIThrottle.Source.MEMBERSHIP
            ).exists()
        )


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class EnforcementTest(SSOFixtureMixin, TestCase):
    """Password sign-in, registration and resets on SSO-required domains."""

    def setUp(self) -> None:
        super().setUp()
        self.user = UserProfileWithParentsFactory.create(
            user__email=f"ada@{DOMAIN}"
        ).user

    def _sign_in_with_password(self, user: User):
        """Post the sign-in form with the factory's password."""
        return self.client.post(
            reverse("sign-in"),
            {"username": user.username, "password": "password"},
        )

    def test_optional_domain_allows_passwords(self) -> None:
        """Can people still use passwords while SSO is only offered?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        self.assertIsNone(requirement_for_user(self.user))
        r = self._sign_in_with_password(self.user)
        self.assertEqual(r.status_code, 302)

    def test_password_sign_in_refused(self) -> None:
        """Is a correct password refused once SSO is required?"""
        self.require_sso()

        r = self._sign_in_with_password(self.user)

        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "requires single sign-on")
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(
            AuthEvent.objects.filter(
                user=self.user,
                method=AuthMethod.PASSWORD,
                outcome=AuthOutcome.REFUSED,
            ).exists()
        )

    def test_email_exception_keeps_password(self) -> None:
        """Can a listed address keep signing in with a password?"""
        self.require_sso()
        SSOEmailException.objects.create(
            organization=self.org, email=self.user.email.upper()
        )
        r = self._sign_in_with_password(self.user)
        self.assertEqual(r.status_code, 302)

    def test_linked_account_elsewhere_still_required(self) -> None:
        """Can a linked person get around the policy by changing address?"""
        self.require_sso()
        SocialAccount.objects.create(
            user=self.user, provider="acme", uid="s-1"
        )
        self.user.email = "ada@personal.test"
        self.user.save()

        requirement = requirement_for_user(self.user)

        self.assertIsNotNone(requirement)
        self.assertEqual(
            cast("SSORequirement", requirement).reason,
            RequirementReason.LINKED,
        )

    def test_staff_requirement(self) -> None:
        """Must staff use the staff organization's IdP when switched on?"""
        staff = UserProfileWithParentsFactory.create(
            user__is_staff=True, user__email="staff@free.law.test"
        ).user
        self.org.is_staff_organization = True
        self.org.save()

        with self.subTest("off"):
            self.assertIsNone(requirement_for_user(staff))
        with (
            self.subTest("on"),
            override_settings(SSO_REQUIRED_FOR_STAFF=True),
        ):
            requirement = requirement_for_user(staff)
            self.assertIsNotNone(requirement)
            self.assertEqual(
                cast("SSORequirement", requirement).reason,
                RequirementReason.STAFF,
            )

    def test_registration_refused(self) -> None:
        """Is a new password account on a required domain refused?"""
        self.require_sso()
        form = UserCreationFormExtended(
            {
                "username": "newperson",
                "email": f"new@{DOMAIN}",
                "password1": "a-long-Unusual-passw0rd",
                "password2": "a-long-Unusual-passw0rd",
            }
        )
        form.is_valid()
        self.assertIn("email", form.errors)
        self.assertIn("requires single sign-on", str(form.errors["email"]))

    def test_email_change_refused(self) -> None:
        """Can't somebody move their account onto a required domain?"""
        self.require_sso()
        outsider = UserProfileWithParentsFactory.create().user
        form = UserForm(
            {
                "email": f"outsider@{DOMAIN}",
                "first_name": "Out",
                "last_name": "Sider",
            },
            instance=outsider,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_email_change_allowed_for_linked_member(self) -> None:
        """Can a linked member switch between their organization's addresses?"""
        self.require_sso()
        OrganizationMembershipFactory.create(
            organization=self.org, user=self.user
        )
        form = UserForm(
            {
                "email": f"ada.lovelace@{DOMAIN}",
                "first_name": "Ada",
                "last_name": "Lovelace",
            },
            instance=self.user,
        )
        self.assertNotIn("email", form.errors)

    def test_password_reset_sends_sso_note(self) -> None:
        """Does a reset request get a "use SSO" note instead of a link?"""
        self.require_sso()
        form = CustomPasswordResetForm({"email": self.user.email})
        self.assertTrue(form.is_valid())

        form.save(
            domain_override="courtlistener.test",
            email_template_name="register/password_reset_email.html",
            request=RequestFactory().post(
                "/", headers={"cloudfront-viewer-address": "203.0.113.9:443"}
            ),
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("single sign-on", mail.outbox[0].body)
        self.assertNotIn("confirm-password/", mail.outbox[0].body)
        self.assertIn(
            f"{reverse('contact')}?issue_type=support", mail.outbox[0].body
        )
        self.assertTrue(
            AuthEvent.objects.filter(
                method=AuthMethod.PASSWORD_RESET,
                outcome=AuthOutcome.REFUSED,
                ip_address="203.0.113.9",
            ).exists()
        )

    def test_password_reset_for_email_exception(self) -> None:
        """Does an exempt account on a required domain still get a link?"""
        self.require_sso()
        SSOEmailException.objects.create(
            organization=self.org, email=self.user.email
        )
        form = CustomPasswordResetForm({"email": self.user.email})
        self.assertTrue(form.is_valid())
        form.save(
            domain_override="courtlistener.test",
            email_template_name="register/password_reset_email.html",
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("single sign-on", mail.outbox[0].body)

    def test_password_reset_for_sso_created_account(self) -> None:
        """Can an SSO-made account set a password once SSO no longer applies?

        Support moves a departed employee's account to a personal address;
        the account has no password, so a reset is how they get one.
        """
        user = UserProfileWithParentsFactory.create(
            user__email="ada@personal.test"
        ).user
        user.set_unusable_password()
        user.save()
        SocialAccount.objects.create(user=user, provider="acme", uid="ada")
        bot = UserProfileWithParentsFactory.create(
            user__email="bot@personal.test"
        ).user
        bot.set_unusable_password()
        bot.save()

        for account, expect_link in ((user, True), (bot, False)):
            with self.subTest(account=account.email):
                mail.outbox = []
                form = CustomPasswordResetForm({"email": account.email})
                self.assertTrue(form.is_valid())
                form.save(
                    domain_override="courtlistener.test",
                    email_template_name="register/password_reset_email.html",
                )
                self.assertEqual(len(mail.outbox), 1)
                self.assertEqual(
                    "confirm-password/" in mail.outbox[0].body, expect_link
                )

    def test_basic_auth_refused(self) -> None:
        """Is HTTP Basic auth refused for SSO-required accounts?"""
        self.require_sso()
        credentials = base64.b64encode(
            f"{self.user.username}:password".encode()
        ).decode()
        request = Request(
            RequestFactory().get(
                "/api/rest/v4/", HTTP_AUTHORIZATION=f"Basic {credentials}"
            )
        )
        with self.assertRaises(AuthenticationFailed):
            ReplicaRoutingBasicAuthentication().authenticate(request)
        self.assertTrue(
            AuthEvent.objects.filter(
                method=AuthMethod.BASIC_AUTH, outcome=AuthOutcome.REFUSED
            ).exists()
        )

    def test_middleware_ends_password_sessions(self) -> None:
        """Is a password session ended once SSO becomes required?"""
        self.client.force_login(self.user)
        self.require_sso()

        r = self.client.get(reverse("view_settings"))

        self.assertEqual(r.status_code, 302)
        self.assertEqual(
            r["Location"],
            f"{self.connection.get_login_url()}?"
            + urlencode({"next": reverse("view_settings")}),
        )
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_middleware_keeps_sso_sessions(self) -> None:
        """Does a session from the organization's IdP survive?"""
        self.require_sso()
        self.client.force_login(self.user)
        session = self.client.session
        session[SSO_ORGANIZATION_KEY] = self.org.pk
        session.save()

        r = self.client.get(reverse("view_settings"))

        self.assertEqual(r.status_code, 200)

    def test_middleware_does_not_renew_sessions(self) -> None:
        """Does the policy check leave the session cookie alone?"""
        self.client.force_login(self.user)

        r = self.client.get(reverse("view_settings"))

        self.assertEqual(r.status_code, 200)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, r.cookies)

    def test_failed_password_sign_in_is_logged(self) -> None:
        """Are wrong passwords recorded, without the identifier in clear?"""
        self.client.post(
            reverse("sign-in"),
            {"username": self.user.username, "password": "wrong"},
        )
        event = AuthEvent.objects.get(outcome=AuthOutcome.FAILURE)
        self.assertEqual(event.method, AuthMethod.PASSWORD)
        self.assertNotIn(self.user.username, event.identifier_hash)
        self.assertTrue(event.identifier_hash)


class PasswordTabTest(TestCase):
    """SSO accounts have no password, so they get no Password tab."""

    def test_no_password_no_tab(self) -> None:
        """Is the tab hidden, and the page redirected, without a password?"""
        user = UserProfileWithParentsFactory.create().user
        user.set_unusable_password()
        user.save()
        self.client.force_login(user)

        r = self.client.get(reverse("view_settings"))
        self.assertNotContains(r, reverse("password_change"))
        r = self.client.get(reverse("password_change"))
        self.assertRedirects(r, reverse("view_settings"))

    def test_password_shows_tab(self) -> None:
        """Do accounts with a password still see the tab?"""
        user = UserProfileWithParentsFactory.create().user
        self.client.force_login(user)

        r = self.client.get(reverse("view_settings"))
        self.assertContains(r, reverse("password_change"))


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class PasswordConfirmFormTest(SSOFixtureMixin, TestCase):
    """Confirming sensitive actions without a password."""

    def setUp(self) -> None:
        super().setUp()
        self.user = UserProfileWithParentsFactory.create(
            user__email=f"ada@{DOMAIN}"
        ).user
        self.user.set_unusable_password()
        self.user.save()

    def _request(self, signed_in_ago: int | None):
        """Build a request from the SSO user, signed in some seconds ago."""
        request = RequestFactory().post(reverse("delete_account"))
        request.user = self.user
        request.session = {}  # type: ignore[assignment]
        if signed_in_ago is not None:
            request.session[SSO_AUTHENTICATED_AT_KEY] = (
                int(time.time()) - signed_in_ago
            )
        return request

    def test_recent_sso_login_confirms(self) -> None:
        """Does a recent IdP sign-in stand in for the password?"""
        form = PasswordConfirmForm(self._request(signed_in_ago=60), {})
        self.assertTrue(form.uses_sso)
        self.assertTrue(form.is_valid(), form.errors)

    def test_stale_sso_login_asks_to_sign_in_again(self) -> None:
        """Is somebody who signed in long ago sent back to their IdP?"""
        for ago in (None, 3600):
            with self.subTest(ago=ago):
                form = PasswordConfirmForm(self._request(ago), {})
                self.assertFalse(form.is_valid())
                self.assertIn("sign in again", str(form.errors))

    def test_take_out_hides_password_field(self) -> None:
        """Does the data export page skip the password for SSO accounts?"""
        self.client.force_login(self.user)
        r = self.client.get(reverse("take_out"))
        self.assertContains(r, "instead of a password")
        self.assertNotContains(r, 'name="password"')


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class SSOStartViewTest(SSOFixtureMixin, TestCase):
    """The "sign in with SSO" page."""

    def test_get(self) -> None:
        """Does the page show the address form?"""
        r = self.client.get(reverse("sso_start"))
        self.assertContains(r, "Continue with SSO")

    def test_sign_in_page_links_here(self) -> None:
        """Does the password sign-in page offer SSO?"""
        r = self.client.get(reverse("sign-in"))
        self.assertContains(r, reverse("sso_start"))

    def test_known_domain_continues_to_idp(self) -> None:
        """Does an SSO domain lead to a button that POSTs to the IdP login?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        r = self.client.post(
            reverse("sso_start"), {"email": f"ada@{DOMAIN}", "next": "/"}
        )
        self.assertTemplateUsed(r, "sso/continue.html")
        self.assertContains(r, self.connection.get_login_url())
        self.assertContains(r, f'{reverse("sso_start")}?next=/"')

    def test_oidc_gets_the_address_as_login_hint(self) -> None:
        """Does the typed address reach an OIDC IdP as login_hint?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        email = f"ada+cl@{DOMAIN}"

        r = self.client.post(reverse("sso_start"), {"email": email})
        # Encoded twice, so the "+" survives allauth's second parse.
        self.assertContains(
            r, "?auth_params=login_hint%3Dada%252Bcl%2540acme.test"
        )

        with mock.patch.object(
            SocialAccountAdapter,
            "get_requests_session",
            return_value=FakeIdP(sub="s-1", email=email),
        ):
            r = self.client.post(r.context["login_url"], {"next": "/"})
        self.assertEqual(r.status_code, 302)
        query = parse_qs(urlparse(r["Location"]).query)
        self.assertEqual(query["login_hint"], [email])

    def test_saml_gets_no_login_hint(self) -> None:
        """Is the login_hint left off for a SAML connection?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        self.connection.is_enabled = False
        self.connection.save()
        saml = SSOConnectionFactory.create(
            organization=self.org,
            social_app=SocialAppFactory.create(
                provider="saml", provider_id="acme-saml", client_id="acme"
            ),
        )

        r = self.client.post(reverse("sso_start"), {"email": f"ada@{DOMAIN}"})

        self.assertEqual(r.context["login_url"], saml.get_login_url())
        self.assertNotContains(r, "auth_params")

    def test_id_with_a_slash_is_an_error_page(self) -> None:
        """Does a SocialApp ID that can't go in a URL avoid a 500?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        self.app.provider_id = "acme/law"
        self.app.save()

        r = self.client.post(reverse("sso_start"), {"email": f"ada@{DOMAIN}"})

        self.assertEqual(r.status_code, 503)
        self.assertTemplateUsed(r, "sso/error.html")

    def test_domain_with_enforcement_off_is_not_offered(self) -> None:
        """Are domains still being tested kept off the page?"""
        r = self.client.post(reverse("sso_start"), {"email": f"ada@{DOMAIN}"})
        self.assertTemplateUsed(r, "sso/start.html")
        self.assertContains(r, "use single sign-on with CourtListener")

    def test_unknown_domain(self) -> None:
        """Is somebody whose domain doesn't use SSO pointed to passwords?"""
        r = self.client.post(
            reverse("sso_start"), {"email": "someone@nowhere.test"}
        )
        self.assertContains(r, "nowhere.test")


@override_settings(WAFFLE_CACHE_PREFIX="sso_flag_off")
@override_flag("sso", active=False)
class SSOFlagOffTest(SSOFixtureMixin, TestCase):
    """With the sso flag off, SSO is neither offered nor required."""

    def test_pages_404(self) -> None:
        """Do the SSO pages and IdP URLs 404?"""
        urls = [
            reverse("sso_start"),
            reverse("sso_oidc_initiate", args=["acme"]),
            self.connection.get_login_url(),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_sign_in_page_has_no_link(self) -> None:
        """Is the SSO link left off the sign-in page?"""
        r = self.client.get(reverse("sign-in"))
        self.assertNotContains(r, reverse("sso_start"))

    def test_passwords_allowed(self) -> None:
        """Can people on a required domain still use a password?"""
        self.require_sso()
        user = UserProfileWithParentsFactory.create(
            user__email=f"ada@{DOMAIN}"
        ).user

        r = self.client.post(
            reverse("sign-in"),
            {"username": user.username, "password": "password"},
        )

        self.assertIsNone(requirement_for_user(user))
        self.assertEqual(r.status_code, 302)

    def test_no_organization_benefits(self) -> None:
        """Does a seat give no benefits or API rates while SSO is off?"""
        user = UserProfileWithParentsFactory.create().user
        OrganizationMembershipFactory.create(organization=self.org, user=user)
        sync_user_throttles(user)

        self.assertIsNone(get_effective_membership(user))
        self.assertFalse(user.profile.is_member)
        clear_tiered_cache()
        self.assertNotIn(
            user.username, get_all_throttle_overrides(ThrottleType.API)
        )
        # Kept, so turning SSO on doesn't need a resync.
        self.assertTrue(APIThrottle.objects.filter(user=user).exists())

    def test_notify_command_refuses_to_send(self) -> None:
        """Does the notify command refuse to email people?"""
        with self.assertRaises(CommandError):
            call_command("notify_sso_domain_users", DOMAIN, "--send")


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class AllauthPagePrivacyTest(SSOFixtureMixin, TestCase):
    """The allauth templates CourtListener overrides."""

    def test_allauth_pages_are_private(self) -> None:
        """Are allauth's pages marked noindex, without the base warning?"""
        cases = [
            (self.connection.get_login_url(), 200),
            (reverse("socialaccount_login_cancelled"), 200),
            (reverse("socialaccount_login_error"), 401),
        ]
        for url, status in cases:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertContains(
                    r, 'name="robots" content="noindex', status_code=status
                )
                self.assertNotContains(
                    r, "did not supply the", status_code=status
                )


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class TileSignInTest(SSOFixtureMixin, TestCase):
    """Sign-ins started by the IdP, such as a click on an Okta tile."""

    def setUp(self) -> None:
        super().setUp()
        neon = mock.patch("cl.sso.linking.create_neon_account")
        neon.start()
        self.addCleanup(neon.stop)
        self.user = UserProfileWithParentsFactory.create(
            user__email=f"ada@{DOMAIN}"
        ).user
        idp = mock.patch.object(
            SocialAccountAdapter,
            "get_requests_session",
            return_value=FakeIdP(sub="s-1", email=self.user.email),
        )
        idp.start()
        self.addCleanup(idp.stop)
        SocialAccount.objects.create(
            user=self.user, provider="acme", uid="s-1"
        )
        self.url = reverse("sso_oidc_initiate", kwargs={"provider_id": "acme"})

    def _click_tile(self, method: str = "get", **params: str) -> HttpResponse:
        """Follow the IdP's link here, then complete the login at the IdP.

        :param method: "get" for a link, "post" for a form.
        :param params: The parameters the IdP sends; ``iss`` defaults to
        the connection's issuer.
        :return: The callback's response.
        """
        params.setdefault("iss", ISSUER)
        with self.captureOnCommitCallbacks(execute=True):
            r = getattr(self.client, method)(self.url, params)
            self.assertEqual(r.status_code, 302)
            authorize = urlparse(r["Location"])
            self.assertEqual(authorize.netloc, urlparse(ISSUER).netloc)
            self.query = parse_qs(authorize.query)
            return self.client.get(
                reverse(
                    "openid_connect_callback", kwargs={"provider_id": "acme"}
                ),
                {"code": "auth-code", "state": self.query["state"][0]},
            )

    def test_link_signs_in(self) -> None:
        """Does a plain link from the IdP sign the linked account in?"""
        r = self._click_tile()

        self.assertRedirects(
            r, settings.LOGIN_REDIRECT_URL, fetch_redirect_response=False
        )
        self.assertEqual(
            self.client.session["_auth_user_id"], str(self.user.pk)
        )
        self.assertEqual(self.query["code_challenge_method"], ["S256"])

    def test_new_person_is_asked_for_consent(self) -> None:
        """Does a tile sign-in that would make an account ask for consent?

        It skips the continue page, so consent can't be asked only there.
        """
        SocialAccount.objects.filter(user=self.user).delete()
        self.user.email = "ada@personal.test"
        self.user.save()

        r = self._click_tile()

        self.assertRedirects(
            r, reverse("sso_consent"), fetch_redirect_response=False
        )
        self.assertNotIn("_auth_user_id", self.client.session)

        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(reverse("sso_consent"), {"consent": "on"})

        self.assertRedirects(
            r, settings.LOGIN_REDIRECT_URL, fetch_redirect_response=False
        )
        new_user = SocialAccount.objects.get(uid="s-1").user
        self.assertNotEqual(new_user.pk, self.user.pk)
        self.assertEqual(
            self.client.session["_auth_user_id"], str(new_user.pk)
        )

    def test_form_post_signs_in(self) -> None:
        """Does a form the IdP posts here, without a CSRF token, work?"""
        self.client = self.client_class(enforce_csrf_checks=True)

        self._click_tile(method="post")

        self.assertEqual(
            self.client.session["_auth_user_id"], str(self.user.pk)
        )

    def test_target_link_uri(self) -> None:
        """Is a target on this site honored, and one elsewhere ignored?"""
        cases = [
            (f"{BASE_URL}/alerts/", "/alerts/"),
            ("/alerts/", "/alerts/"),
            ("https://evil.test/", settings.LOGIN_REDIRECT_URL),
        ]
        for target, expected in cases:
            with self.subTest(target=target):
                self.client.logout()
                r = self._click_tile(target_link_uri=target)
                self.assertRedirects(
                    r, expected, fetch_redirect_response=False
                )

    def test_login_hint_is_passed_on(self) -> None:
        """Is the IdP's login_hint sent back to it?"""
        self._click_tile(login_hint=self.user.email)

        self.assertEqual(self.query["login_hint"], [self.user.email])

    def test_issuer_forms(self) -> None:
        """Are trailing slashes and discovery URLs treated as the issuer?"""
        for iss in (f"{ISSUER}/", ISSUER):
            for server_url in (
                ISSUER,
                f"{ISSUER}/.well-known/openid-configuration",
            ):
                with self.subTest(iss=iss, server_url=server_url):
                    self.app.settings = {"server_url": server_url}
                    self.app.save()
                    r = self.client.get(self.url, {"iss": iss})
                    self.assertEqual(r.status_code, 302)

    def test_wrong_or_missing_issuer_is_refused(self) -> None:
        """Is a link that names a different IdP, or none, refused?"""
        for params in ({"iss": "https://other-idp.test"}, {}):
            with self.subTest(params=params):
                r = self.client.get(self.url, params)
                self.assertEqual(r.status_code, 400)
                self.assertTemplateUsed(r, "sso/error.html")
                self.assertContains(r, "initiate login URI", status_code=400)
                self.assertNotIn("_auth_user_id", self.client.session)

    def test_unknown_or_disabled_connection(self) -> None:
        """Do unknown, disabled and SAML connections 404?"""
        saml = SSOConnectionFactory.create(
            organization=self.org,
            social_app=SocialAppFactory.create(
                provider="saml", provider_id="acme-saml", client_id="acme"
            ),
        )
        missing = reverse("sso_oidc_initiate", kwargs={"provider_id": "nope"})
        saml_url = reverse(
            "sso_oidc_initiate", kwargs={"provider_id": saml.provider_id}
        )
        for url in (missing, saml_url):
            with self.subTest(url=url):
                r = self.client.get(url, {"iss": ISSUER})
                self.assertEqual(r.status_code, 404)

        self.connection.is_enabled = False
        self.connection.save()
        r = self.client.get(self.url, {"iss": ISSUER})
        self.assertEqual(r.status_code, 404)

    def test_idp_settings_list_the_urls(self) -> None:
        """Does the connection list the redirect and initiate login URIs?"""
        urls = self.connection.get_idp_settings()

        self.assertEqual(urls["Initiate login URI"], BASE_URL + self.url)
        self.assertEqual(
            urls["Sign-in redirect URI"],
            BASE_URL
            + reverse(
                "openid_connect_callback", kwargs={"provider_id": "acme"}
            ),
        )


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class DomainTest(TestCase):
    """Domain records."""

    def test_free_email_domains_rejected(self) -> None:
        """Can't an organization claim a public email provider?"""
        org = OrganizationFactory.create()
        for name in (
            "Gmail.com",
            "gmail.com.",
            "mail.gmail.com",
            "mailinator.com",
        ):
            with self.subTest(domain=name):
                domain = OrganizationDomain(organization=org, domain=name)
                with self.assertRaises(ValidationError):
                    domain.full_clean()

    def test_enforcement_needs_verification(self) -> None:
        """Can't enforcement be turned on before the domain is verified?"""
        domain = OrganizationDomainFactory.build(
            organization=OrganizationFactory.create(),
            verified_at=None,
            enforcement=Enforcement.REQUIRED,
        )
        with self.assertRaises(ValidationError):
            domain.full_clean()

    def test_save_lowercases(self) -> None:
        """Are domains stored lowercased?"""
        domain = OrganizationDomainFactory.create(domain="Acme.TEST")
        self.assertEqual(domain.domain, "acme.test")


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class SSOConnectionTest(TestCase):
    """Validation of IdP connections."""

    def test_saml_requires_signed_assertions(self) -> None:
        """Is a SAML app that accepts unsigned assertions rejected?"""
        for advanced, valid in (
            ({}, False),
            ({"want_assertion_signed": True}, True),
        ):
            with self.subTest(advanced=advanced):
                app = SocialAppFactory.create(
                    provider="saml",
                    settings={"idp": {}, "advanced": advanced},
                )
                connection = SSOConnectionFactory.build(
                    organization=OrganizationFactory.create(), social_app=app
                )
                if valid:
                    connection.clean()
                else:
                    with self.assertRaises(ValidationError):
                        connection.clean()

    def test_saml_refuses_idp_initiated_sign_in(self) -> None:
        """Is a SAML app that accepts IdP-started sign-ins rejected?"""
        for reject, valid in ((None, True), (True, True), (False, False)):
            advanced: dict[str, bool] = {"want_assertion_signed": True}
            if reject is not None:
                advanced["reject_idp_initiated_sso"] = reject
            with self.subTest(reject_idp_initiated_sso=reject):
                app = SocialAppFactory.create(
                    provider="saml",
                    settings={"idp": {}, "advanced": advanced},
                )
                connection = SSOConnectionFactory.build(
                    organization=OrganizationFactory.create(), social_app=app
                )
                if valid:
                    connection.clean()
                else:
                    with self.assertRaises(ValidationError):
                        connection.clean()

    def test_unsafe_oidc_settings_rejected(self) -> None:
        """Are OIDC app settings that weaken sign-in refused?"""
        for settings_, valid in (
            ({}, True),
            ({"token_auth_method": "client_secret_post"}, True),
            ({"oauth_pkce_enabled": True}, True),
            ({"oauth_pkce_enabled": None}, True),
            ({"oauth_pkce_enabled": False}, False),
            ({"uid_field": "sub"}, True),
            ({"uid_field": "oid"}, False),
            ({"uid_field": "email"}, False),
            ({"uid_field": "preferred_username"}, False),
            ({"openid_configuration_overrides": {}}, True),
            (
                {
                    "openid_configuration_overrides": {
                        "jwks_uri": "https://evil.test/keys"
                    }
                },
                False,
            ),
            ({"email_authentication": True}, False),
            ({"server_url": ""}, False),
            ({"server_url": None}, False),
            ({"server_url": "idp.firm.test"}, False),
        ):
            with self.subTest(settings=settings_):
                app = SocialAppFactory.create(
                    settings={"server_url": ISSUER, **settings_}
                )
                self.assertEqual(get_settings_error(app) is None, valid)

    def test_http_server_url_only_allowed_in_development(self) -> None:
        """Is a plain HTTP issuer URL refused in production?"""
        app = SocialAppFactory.create(
            settings={"server_url": "http://idp.firm.test"}
        )
        for development in (True, False):
            with (
                self.subTest(development=development),
                override_settings(DEVELOPMENT=development),
            ):
                self.assertEqual(get_settings_error(app) is None, development)

    def test_unsafe_saml_settings_rejected(self) -> None:
        """Are SAML app settings that weaken sign-in refused?"""
        email_oid = "urn:oid:0.9.2342.19200300.100.1.3"
        formats = "urn:oasis:names:tc:SAML:"
        persistent = ":nameid-format:persistent"
        email = ":nameid-format:emailAddress"
        for settings_, valid in (
            ({}, True),
            ({"use_nameid_for_email": False}, True),
            ({"use_nameid_for_email": True}, False),
            ({"email_authentication": True}, False),
            ({"advanced": {"strict": True}}, True),
            ({"advanced": {"strict": False}}, False),
            ({"advanced": None}, False),
            (
                {"advanced": {"name_id_format": f"{formats}2.0{persistent}"}},
                True,
            ),
            ({"advanced": {"name_id_format": f"{formats}1.1{email}"}}, False),
            ({"attribute_mapping": ["email"]}, False),
            ({"attribute_mapping": {"email": "user.email"}}, True),
            ({"attribute_mapping": {"uid": "id", "email": "email"}}, True),
            ({"attribute_mapping": {"uid": "email"}}, False),
            ({"attribute_mapping": {"uid": ["id", email_oid]}}, False),
            ({"attribute_mapping": {"uid": "x", "email": ["x"]}}, False),
            ({"attribute_mapping": {"uid": 5}}, False),
            ({"attribute_mapping": {"email": [None]}}, False),
        ):
            with self.subTest(settings=settings_):
                app = SocialAppFactory.create(
                    provider="saml", settings=settings_
                )
                self.assertEqual(get_settings_error(app) is None, valid)

    def test_connection_checks_the_apps_settings(self) -> None:
        """Does attaching an app with unsafe settings fail, not crash?"""
        for settings_ in ({"uid_field": "email"}, ["not", "an", "object"]):
            with self.subTest(settings=settings_):
                connection = SSOConnectionFactory.build(
                    organization=OrganizationFactory.create(),
                    social_app=SocialAppFactory.create(settings=settings_),
                )
                with self.assertRaises(ValidationError) as cm:
                    connection.clean()
                self.assertIn("social_app", cm.exception.message_dict)

    def test_id_with_a_slash_rejected(self) -> None:
        """Is a SocialApp ID that can't go in this site's URLs rejected?"""
        for provider, field in (
            ("saml", "client_id"),
            ("openid_connect", "provider_id"),
        ):
            with self.subTest(provider=provider):
                app = SocialAppFactory.create(
                    provider=provider,
                    settings={
                        "idp": {},
                        "advanced": {"want_assertion_signed": True},
                    },
                    **{field: "https://idp.firm.test/app"},
                )
                connection = SSOConnectionFactory.build(
                    organization=OrganizationFactory.create(), social_app=app
                )
                with self.assertRaises(ValidationError):
                    connection.clean()
                self.assertIsNone(connection.get_login_url())
                self.assertEqual(connection.get_idp_settings(), {})

    def test_provider_id_required(self) -> None:
        """Must every connection have its own provider ID?"""
        connection = SSOConnectionFactory.build(
            organization=OrganizationFactory.create(),
            social_app=SocialAppFactory.create(provider_id=""),
        )
        with self.assertRaises(ValidationError):
            connection.clean()

    def test_missing_social_app_is_a_validation_error(self) -> None:
        """Is a connection with no SocialApp a form error, not a crash?"""
        connection = SSOConnection(organization=OrganizationFactory.create())
        with self.assertRaises(ValidationError) as cm:
            connection.full_clean()
        self.assertIn("social_app", cm.exception.message_dict)

    def test_shared_provider_id_rejected(self) -> None:
        """Is a provider ID that another SocialApp uses rejected?"""
        SocialAppFactory.create(provider_id="shared")
        connection = SSOConnectionFactory.build(
            organization=OrganizationFactory.create(),
            social_app=SocialAppFactory.create(provider_id="shared"),
        )
        with self.assertRaises(ValidationError):
            connection.clean()

    def test_shared_provider_id_matches_no_connection(self) -> None:
        """Is a login refused when two connections share a provider ID?"""
        sociallogin = cast(
            "SocialLogin", mock.Mock(account=mock.Mock(provider="shared"))
        )
        SSOConnectionFactory.create(
            social_app=SocialAppFactory.create(provider_id="shared")
        )
        self.assertIsNotNone(get_connection(sociallogin))

        SSOConnectionFactory.create(
            social_app=SocialAppFactory.create(provider_id="shared")
        )
        self.assertIsNone(get_connection(sociallogin))


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class RequirementForUserTest(SSOFixtureMixin, TestCase):
    """requirement_for_user's rule for linked accounts."""

    def test_linked_account_must_use_sso(self) -> None:
        """Does an IdP link count, whatever the membership's source?"""
        self.require_sso()
        user = UserFactory.create(email="ada@personal.test")
        OrganizationMembershipFactory.create(
            organization=self.org, user=user, source=MembershipSource.MANUAL
        )
        self.assertIsNone(requirement_for_user(user))

        SocialAccount.objects.create(user=user, provider="acme", uid="s-1")

        requirement = requirement_for_user(user)
        self.assertIsNotNone(requirement)
        requirement = cast("SSORequirement", requirement)
        self.assertEqual(requirement.organization, self.org)
        self.assertEqual(requirement.reason, RequirementReason.LINKED)


@override_settings(WAFFLE_CACHE_PREFIX="sso_requirement_connection")
@override_flag("sso", active=True)
class RequirementConnectionTest(SSOFixtureMixin, TestCase):
    """Where SSO refusals send people, and disabled connections.

    Refusals go to the requirement's connection, and an organization with no
    enabled connection requires nothing.
    """

    def setUp(self) -> None:
        super().setUp()
        self.login_url = cast("str", self.connection.get_login_url())
        self.settings_url = reverse("view_settings")
        self.staff = UserProfileWithParentsFactory.create(
            user__is_staff=True, user__email="staff@free.law.test"
        ).user
        self.linked = UserProfileWithParentsFactory.create(
            user__email="ada@personal.test"
        ).user
        SocialAccount.objects.create(
            user=self.linked, provider="acme", uid="s-1"
        )
        self.member = UserProfileWithParentsFactory.create(
            user__email=f"ada@{DOMAIN}"
        ).user
        self.org.is_staff_organization = True
        self.org.save()
        self.require_sso()

    def _expected_redirect(self) -> str:
        """The IdP login URL, coming back to the settings page."""
        return f"{self.login_url}?" + urlencode({"next": self.settings_url})

    @override_settings(SSO_REQUIRED_FOR_STAFF=True)
    def test_staff_on_other_address_sent_to_staff_idp(self) -> None:
        """Is staff on a non-staff-org address sent to the staff IdP?"""
        requirement = cast("SSORequirement", requirement_for_user(self.staff))
        self.assertEqual(requirement.reason, RequirementReason.STAFF)
        self.assertEqual(requirement.connection, self.connection)

        self.client.force_login(self.staff)
        r = self.client.get(self.settings_url)

        self.assertEqual(r.status_code, 302)
        self.assertEqual(r["Location"], self._expected_redirect())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_linked_user_on_changed_email_sent_to_idp(self) -> None:
        """Is a linked person on a personal address sent to their IdP?"""
        requirement = cast("SSORequirement", requirement_for_user(self.linked))
        self.assertEqual(requirement.reason, RequirementReason.LINKED)
        self.assertEqual(requirement.connection, self.connection)

        self.client.force_login(self.linked)
        r = self.client.get(self.settings_url)

        self.assertEqual(r.status_code, 302)
        self.assertEqual(r["Location"], self._expected_redirect())

    @override_settings(SSO_REQUIRED_FOR_STAFF=True)
    def test_disabled_connection_requires_nothing(self) -> None:
        """Does disabling the only connection keep everybody signed in?"""
        self.connection.is_enabled = False
        self.connection.save()

        self.assertIsNone(requirement_for_email(self.member.email))
        for user in (self.staff, self.linked, self.member):
            with self.subTest(email=user.email):
                self.assertIsNone(requirement_for_user(user))
                self.client.force_login(user)
                r = self.client.get(self.settings_url)
                self.assertEqual(r.status_code, 200)
                self.client.logout()

    def test_later_linked_organization_still_applies(self) -> None:
        """Is the next linked organization checked when the first is skipped?"""
        second = OrganizationFactory.create()
        OrganizationDomainFactory.create(
            organization=second, enforcement=Enforcement.REQUIRED
        )
        second_connection = SSOConnectionFactory.create(organization=second)
        SocialAccount.objects.create(
            user=self.linked,
            provider=second_connection.social_app.provider_id,
            uid="s-2",
        )
        requirement = cast("SSORequirement", requirement_for_user(self.linked))
        self.assertEqual(requirement.organization, self.org)

        with self.subTest("first organization's connection disabled"):
            self.connection.is_enabled = False
            self.connection.save()
            requirement = cast(
                "SSORequirement", requirement_for_user(self.linked)
            )
            self.assertEqual(requirement.organization, second)
            self.assertEqual(requirement.connection, second_connection)

        with self.subTest("email exception at the first organization"):
            self.connection.is_enabled = True
            self.connection.save()
            SSOEmailException.objects.create(
                organization=self.org, email=self.linked.email
            )
            requirement = cast(
                "SSORequirement", requirement_for_user(self.linked)
            )
            self.assertEqual(requirement.organization, second)
            self.assertEqual(requirement.connection, second_connection)

    def test_password_sign_in_refusal_links_to_idp(self) -> None:
        """Does the sign-in refusal link to the IdP and keep ``next``?"""
        r = self.client.post(
            reverse("sign-in"),
            {
                "username": self.linked.username,
                "password": "password",
                "next": "/alerts/",
            },
        )

        self.assertContains(r, "requires single sign-on")
        self.assertContains(
            r, f"{self.login_url}?{urlencode({'next': '/alerts/'})}"
        )

    def test_refusal_message_links_to_connection(self) -> None:
        """Does the message link the connection's login URL?"""
        requirement = cast("SSORequirement", requirement_for_user(self.linked))
        with self.subTest("next kept"):
            message = refusal_message(
                requirement, self.linked.email, next_url="/alerts/"
            )
            self.assertIn(
                f'href="{self.login_url}?{urlencode({"next": "/alerts/"})}"',
                message,
            )
        with self.subTest("no next"):
            message = refusal_message(requirement, self.linked.email)
            self.assertIn(f'href="{self.login_url}"', message)
        with self.subTest("off-site next dropped"):
            self.assertEqual(
                requirement_login_url(
                    requirement, next_url="https://evil.test/"
                ),
                self.login_url,
            )

    def test_broken_login_url_falls_back_to_sso_page(self) -> None:
        """Is the SSO page used when the connection has no login URL?"""
        self.app.provider_id = "acme/law"
        self.app.save()
        requirement = cast("SSORequirement", requirement_for_user(self.member))

        url = requirement_login_url(
            requirement, email=self.member.email, next_url="/alerts/"
        )

        self.assertEqual(
            url,
            f"{reverse('sso_start')}?"
            + urlencode({"email": self.member.email, "next": "/alerts/"}),
        )


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class NotifyDomainUsersTest(SSOFixtureMixin, TestCase):
    """The notify_sso_domain_users command."""

    def test_dry_run_then_send(self) -> None:
        """Does it list people first and only email them with --send?"""
        user = UserProfileWithParentsFactory.create(
            user__email=f"ada@{DOMAIN}"
        ).user
        UserProfileWithParentsFactory.create(user__email="bob@other.test")

        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()

        out = StringIO()
        call_command("notify_sso_domain_users", DOMAIN, stdout=out)
        self.assertIn("1 confirmed account(s)", out.getvalue())
        self.assertEqual(len(mail.outbox), 0)

        call_command("notify_sso_domain_users", DOMAIN, "--send", stdout=out)
        self.assertEqual([m.to for m in mail.outbox], [[user.email]])

    def test_skips_exceptions_and_shared_addresses(self) -> None:
        """Are exempt and shared addresses left out?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        SSOEmailException.objects.create(
            organization=self.org, email=f"Contractor@{DOMAIN}"
        )
        for email in [
            f"contractor@{DOMAIN}",
            f"ada@{DOMAIN}",
            f"ADA@{DOMAIN.upper()}",
        ]:
            UserProfileWithParentsFactory.create(user__email=email)
        user = UserProfileWithParentsFactory.create(
            user__email=f"bob@{DOMAIN}"
        ).user

        out = StringIO()
        call_command("notify_sso_domain_users", DOMAIN, "--send", stdout=out)

        self.assertIn(f"ada@{DOMAIN}", out.getvalue())
        self.assertEqual([m.to for m in mail.outbox], [[user.email]])

    def test_skips_addresses_shared_with_a_linked_account(self) -> None:
        """Is an unlinked account left out when a linked one shares it?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        for _ in range(2):
            user = UserProfileWithParentsFactory.create(
                user__email=f"ada@{DOMAIN}"
            ).user
        SocialAccount.objects.create(user=user, provider="acme", uid="s-1")

        out = StringIO()
        call_command("notify_sso_domain_users", DOMAIN, "--send", stdout=out)

        self.assertIn(f"ada@{DOMAIN}", out.getvalue())
        self.assertEqual(len(mail.outbox), 0)

    def test_refuses_to_send_when_sso_is_off(self) -> None:
        """Does --send stop when the domain doesn't offer SSO?"""
        UserProfileWithParentsFactory.create(user__email=f"ada@{DOMAIN}")

        with self.assertRaises(CommandError):
            call_command(
                "notify_sso_domain_users", DOMAIN, "--send", stdout=StringIO()
            )
        self.assertEqual(len(mail.outbox), 0)

    def test_keeps_sending_after_a_failure(self) -> None:
        """Does one failed email leave the rest sent?"""
        self.domain.enforcement = Enforcement.OPTIONAL
        self.domain.save()
        for name in ["ada", "bob"]:
            UserProfileWithParentsFactory.create(
                user__email=f"{name}@{DOMAIN}"
            )
        command = "cl.sso.management.commands.notify_sso_domain_users"
        with mock.patch(
            f"{command}.send_mail", side_effect=[Exception, 1]
        ) as send:
            out = StringIO()
            call_command(
                "notify_sso_domain_users", DOMAIN, "--send", stdout=out
            )

        self.assertEqual(send.call_count, 2)
        self.assertIn(f"Failed: ada@{DOMAIN}", out.getvalue())


class PruneAuthEventsTest(TestCase):
    """The prune_auth_events command."""

    @override_settings(PRIVACY_POLICY_CUTOFF_DAYS=84)
    def test_prunes_events_past_cutoff(self) -> None:
        """Are events past the cutoff deleted and newer ones kept?"""
        now = timezone.now()
        with time_machine.travel(now - timedelta(days=100), tick=False):
            old = AuthEventFactory.create_batch(3)
        with time_machine.travel(now - timedelta(days=84), tick=False):
            at_cutoff = AuthEventFactory.create()
        with time_machine.travel(now - timedelta(days=82), tick=False):
            recent = AuthEventFactory.create()

        out = StringIO()
        with time_machine.travel(now, tick=False):
            # A batch size of 2 makes the old rows take two batches.
            call_command("prune_auth_events", "--batch-size", "2", stdout=out)

        self.assertFalse(
            AuthEvent.objects.filter(pk__in=[e.pk for e in old]).exists()
        )
        self.assertFalse(AuthEvent.objects.filter(pk=at_cutoff.pk).exists())
        self.assertTrue(AuthEvent.objects.filter(pk=recent.pk).exists())
        self.assertIn("Deleted 4 AuthEvent records", out.getvalue())


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class RecordAuthEventTest(TestCase):
    """Which IP address goes into the sign-in audit log?"""

    def test_ip_address(self) -> None:
        """Is the IP taken only from CloudFront's viewer header?"""
        factory = RequestFactory()
        cases = [
            (
                "CloudFront header",
                factory.post(
                    "/",
                    headers={"cloudfront-viewer-address": "203.0.113.9:443"},
                ),
                "203.0.113.9",
            ),
            (
                "REMOTE_ADDR only",
                factory.post("/", REMOTE_ADDR="10.0.0.5"),
                None,
            ),
            (
                "malformed header",
                factory.post(
                    "/",
                    headers={"cloudfront-viewer-address": "nonsense"},
                    REMOTE_ADDR="10.0.0.5",
                ),
                None,
            ),
            ("no request", None, None),
        ]
        for label, request, expected in cases:
            with self.subTest(label):
                event = record_auth_event(
                    request=request,
                    method=AuthMethod.PASSWORD,
                    outcome=AuthOutcome.FAILURE,
                )
                event.refresh_from_db()
                self.assertEqual(event.ip_address, expected)


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class AccountDeletionTest(SSOFixtureMixin, TestCase):
    """Deleting an account removes its SSO links."""

    def test_delete_user_assets(self) -> None:
        """Are the identity link and organization membership deleted?"""
        user = UserProfileWithParentsFactory.create().user
        SocialAccount.objects.create(user=user, provider="acme", uid="s-1")
        OrganizationMembershipFactory.create(organization=self.org, user=user)

        delete_user_assets(user)

        self.assertFalse(SocialAccount.objects.filter(user=user).exists())
        self.assertFalse(
            OrganizationMembership.objects.filter(user=user).exists()
        )

    def test_delete_leaves_no_membership_throttles(self) -> None:
        """Are API throttles gone for a member who also holds a seat?"""
        user = UserProfileWithParentsFactory.create().user
        NeonMembershipFactory.create(
            user=user, level=NeonMembershipLevel.TIER_1
        )
        OrganizationMembershipFactory.create(organization=self.org, user=user)
        sync_user_throttles(user)

        with self.captureOnCommitCallbacks(execute=True):
            delete_user_assets(user)

        self.assertFalse(APIThrottle.objects.filter(user=user).exists())


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class IdentityAdminTest(SSOFixtureMixin, TestCase):
    """The admin pages that decide who an SSO sign-in signs in as."""

    SECRET = "s3cret-from-the-idp"
    PRIVATE_KEY = "MIIEvQ-private-key"

    def setUp(self) -> None:
        super().setUp()
        self.app.secret = self.SECRET
        self.app.save()
        self.url = self.change_url(self.app)
        self.client.force_login(
            UserFactory.create(is_staff=True, is_superuser=True)
        )

    @staticmethod
    def change_url(app: SocialApp) -> str:
        """Return an app's admin page."""
        return reverse("admin:socialaccount_socialapp_change", args=[app.pk])

    @staticmethod
    def staff_with(*perms: str) -> User:
        """Make a staff user with only these permissions.

        :param perms: Names as has_perm() takes them, e.g. "auth.view_user".
        :return: The user.
        """
        user = UserFactory.create(is_staff=True)
        for perm in perms:
            app_label, codename = perm.split(".")
            user.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label=app_label, codename=codename
                )
            )
        return user

    def form_data(self, app: SocialApp, **changes: Any) -> dict[str, Any]:
        """Return what the browser posts for an app, with some changes.

        :param app: The app being edited.
        :param changes: Form fields to change. Settings can be a dict.
        :return: The POST data. The secret is blank, as on the page.
        """
        data = {
            "provider": app.provider,
            "provider_id": app.provider_id,
            "name": app.name,
            "client_id": app.client_id,
            "secret": "",
            "settings": app.settings,
            "sites": [site.pk for site in app.sites.all()],
            **changes,
        }
        return {
            **data,
            "settings": json.dumps(data["settings"]),
            # The page's hidden copy, for spotting changes.
            "initial-settings": json.dumps(hide_private_key(app.settings)),
        }

    def saml_app(self) -> SocialApp:
        """Make a valid SAML app that holds a private key."""
        return SocialAppFactory.create(
            provider="saml",
            client_id="acme-saml",
            settings={
                "idp": {
                    "entity_id": "https://idp.firm.test",
                    "metadata_url": "https://idp.firm.test/metadata",
                },
                "advanced": {
                    "want_assertion_signed": True,
                    "private_key": self.PRIVATE_KEY,
                },
            },
        )

    def test_unused_pages_are_gone(self) -> None:
        """Are allauth's unused models left out of the admin?"""
        for model in (SocialToken, EmailAddress, EmailConfirmation):
            with self.subTest(model=model.__name__):
                self.assertFalse(admin.site.is_registered(model))
                with self.assertRaises(NoReverseMatch):
                    reverse(
                        f"admin:{model._meta.app_label}_"
                        f"{model._meta.model_name}_changelist"
                    )

    def test_secret_never_shown(self) -> None:
        """Is the secret left out of the page, even when a save fails?"""
        r = self.client.get(self.url)
        self.assertContains(r, "A secret is saved.")
        self.assertNotContains(r, self.SECRET)

        r = self.client.post(
            self.url, self.form_data(self.app, name="", secret="brand-new")
        )
        self.assertContains(r, "This field is required.")
        self.assertNotContains(r, self.SECRET)
        self.assertNotContains(r, "brand-new")
        self.assertContains(r, "Not saved. Enter the new secret again.")

        self.app.secret = ""
        self.app.save()
        self.assertContains(self.client.get(self.url), "No secret is saved.")

    def test_blank_secret_keeps_the_saved_one(self) -> None:
        """Does a blank secret keep the old one, and a new one replace it?"""
        for secret, expected, changed in (
            ("", self.SECRET, []),
            ("brand-new", "brand-new", ["Secret key"]),
        ):
            with self.subTest(secret=secret):
                r = self.client.post(
                    self.url, self.form_data(self.app, secret=secret)
                )
                self.assertEqual(r.status_code, 302)
                self.app.refresh_from_db()
                self.assertEqual(self.app.secret, expected)
                # The admin's history names the field, not its value.
                message = LogEntry.objects.latest("pk").change_message
                self.assertEqual(
                    json.loads(message),
                    [{"changed": {"fields": changed}}] if changed else [],
                )

    def test_saved_secret_cant_be_sent_elsewhere(self) -> None:
        """Does changing where the secret is sent mean entering it again?"""
        settings_ = {"server_url": "https://elsewhere.test"}

        r = self.client.post(
            self.url, self.form_data(self.app, settings=settings_)
        )
        self.assertContains(r, "Enter the secret again")
        self.app.refresh_from_db()
        self.assertEqual(self.app.settings, {"server_url": ISSUER})

        r = self.client.post(
            self.url,
            self.form_data(self.app, settings=settings_, secret="brand-new"),
        )
        self.assertEqual(r.status_code, 302)
        self.app.refresh_from_db()
        self.assertEqual(self.app.settings, settings_)

    def test_saml_private_key_never_shown(self) -> None:
        """Is the SAML private key masked, and kept by saving the mask?"""
        app = self.saml_app()
        url = self.change_url(app)
        advanced = app.settings["advanced"]

        def with_key(key: str) -> dict[str, Any]:
            """Return the app's settings with another private key."""
            return {
                **app.settings,
                "advanced": {**advanced, "private_key": key},
            }

        r = self.client.get(url)
        self.assertContains(r, HIDDEN_KEY)
        self.assertNotContains(r, self.PRIVATE_KEY)

        r = self.client.post(
            url, self.form_data(app, name="", settings=with_key("new-key"))
        )
        # HIDDEN_KEY is in the help text too, so look at the field itself.
        shown = r.context["adminform"].form["settings"].value()
        self.assertIn(UNSAVED_KEY, shown)
        self.assertNotIn(HIDDEN_KEY, shown)
        self.assertNotContains(r, "new-key")
        # Saving that page again must not quietly keep the old key.
        r = self.client.post(
            url, self.form_data(app, settings=with_key(UNSAVED_KEY))
        )
        self.assertContains(r, "Enter the SAML private key again.")

        # A failed save that left the key alone still shows it as saved.
        r = self.client.post(
            url, self.form_data(app, name="", settings=with_key(HIDDEN_KEY))
        )
        shown = r.context["adminform"].form["settings"].value()
        self.assertIn(HIDDEN_KEY, shown)

        for key, expected, changes in (
            (HIDDEN_KEY, self.PRIVATE_KEY, 0),
            ("new-key", "new-key", 1),
        ):
            with self.subTest(key=key):
                r = self.client.post(
                    url, self.form_data(app, settings=with_key(key))
                )
                self.assertEqual(r.status_code, 302)
                app.refresh_from_db()
                self.assertEqual(
                    app.settings["advanced"]["private_key"], expected
                )
                message = LogEntry.objects.latest("pk").change_message
                self.assertEqual(len(json.loads(message)), changes)

        # There is nothing behind the mask on an app without a key.
        app.settings = {"advanced": {"want_assertion_signed": True}}
        app.save()
        r = self.client.post(
            url, self.form_data(app, settings=with_key(HIDDEN_KEY))
        )
        self.assertContains(r, "Enter the SAML private key again.")

    def test_secrets_kept_out_of_sentry(self) -> None:
        """Are the secrets missing from the report of a crashed save?"""
        app = self.saml_app()
        app.secret = self.SECRET
        app.save()
        data = self.form_data(
            app, name="Renamed", settings=hide_private_key(app.settings)
        )
        with mock.patch(
            "django.db.models.base.Model._do_update",
            autospec=True,
            side_effect=OperationalError,
        ):
            try:
                self.client.post(self.change_url(app), data)
            except OperationalError:
                event, _ = event_from_exception(
                    sys.exc_info(), client_options=SENTRY_DEFAULT_OPTIONS
                )
            else:
                self.fail("The save didn't crash.")

        self.assertIn(self.SECRET, str(event))
        self.assertIn(self.PRIVATE_KEY, str(event))
        event = scrub_sensitive_data(
            {**event, "request": {"data": {"secret": "brand-new"}}}
        )
        self.assertNotIn(self.SECRET, str(event))
        self.assertNotIn(self.PRIVATE_KEY, str(event))
        self.assertEqual(event["request"]["data"], "[Filtered]")

    def test_site_is_required_and_preselected(self) -> None:
        """Is an app put on the current site, without which it's a 404?"""
        r = self.client.get(reverse("admin:socialaccount_socialapp_add"))
        self.assertEqual(
            r.context["adminform"].form["sites"].value(), [settings.SITE_ID]
        )
        r = self.client.post(self.url, self.form_data(self.app, sites=[]))
        self.assertFormError(
            r.context["adminform"].form, "sites", "This field is required."
        )

    def test_blank_settings_dont_crash(self) -> None:
        """Do blank settings get a message rather than a 500?"""
        data = {**self.form_data(self.app, secret="new"), "settings": ""}
        r = self.client.post(self.url, data)
        self.assertContains(r, "server_url")
        self.assertEqual(r.status_code, 200)

    def test_secret_cant_be_guessed_by_filtering(self) -> None:
        """Are list filters on the fields that hold secrets refused?"""
        url = reverse("admin:socialaccount_socialapp_changelist")
        for lookup in (
            "secret__startswith",
            "settings__advanced__private_key__startswith",
            # The same fields, by way of another model and back.
            "sso_connection__social_app__secret__startswith",
            "sites__socialapp__secret__startswith",
        ):
            with self.subTest(lookup=lookup):
                r = self.client.get(url, {lookup: "s"})
                self.assertEqual(r.status_code, 400)
        r = self.client.get(url, {"provider": "openid_connect"})
        self.assertContains(r, self.app.name)

    def test_valid_apps_save(self) -> None:
        """Can staff add ordinary OIDC and SAML apps?"""
        for app in (
            SocialAppFactory.build(settings={"server_url": ISSUER}),
            SocialAppFactory.build(
                provider="saml",
                secret="",
                settings={
                    "idp": {
                        "entity_id": "https://idp.firm.test",
                        "sso_url": "https://idp.firm.test/sso",
                        "x509cert": "MIIC",
                    },
                    "attribute_mapping": {"uid": "id", "email": "email"},
                    "advanced": {"want_assertion_signed": True},
                },
            ),
        ):
            with self.subTest(provider=app.provider):
                data = self.form_data(self.app)
                for field in ("provider", "provider_id", "name", "client_id"):
                    data[field] = getattr(app, field)
                data["secret"] = app.secret
                data["settings"] = json.dumps(app.settings)

                r = self.client.post(
                    reverse("admin:socialaccount_socialapp_add"), data
                )

                self.assertEqual(r.status_code, 302)
                saved = SocialApp.objects.get(provider_id=app.provider_id)
                self.assertEqual(saved.secret, app.secret)
                self.assertEqual(saved.settings, app.settings)

    def test_connection_rules_apply_to_the_app_page(self) -> None:
        """Does the app's own page refuse what the organization's does?"""
        SocialAppFactory.create(provider_id="taken")
        for changes, message in (
            ({"provider_id": ""}, "unique provider ID"),
            ({"provider_id": "taken"}, "already uses this provider ID"),
            ({"provider_id": "https://a.test/b"}, "no slashes"),
            (
                {
                    "provider": "saml",
                    "provider_id": "new",
                    "secret": "brand-new",
                    "settings": {"idp": {}},
                },
                "want_assertion_signed",
            ),
            (
                {
                    "provider_id": "new",
                    "settings": {"server_url": ISSUER, "uid_field": "email"},
                },
                'Remove "uid_field"',
            ),
        ):
            for url in (
                self.url,
                reverse("admin:socialaccount_socialapp_add"),
            ):
                with self.subTest(changes=changes, url=url):
                    r = self.client.post(
                        url, self.form_data(self.app, **changes)
                    )
                    self.assertEqual(r.status_code, 200)
                    errors = r.context["adminform"].form.non_field_errors()
                    self.assertIn(message, " ".join(errors))
        self.app.refresh_from_db()
        self.assertEqual(self.app.provider_id, "acme")

    def test_app_needs_change_permission(self) -> None:
        """Can only staff who can edit apps open them?"""
        for perm, status in (
            ("socialaccount.change_socialapp", 200),
            # Django's read-only page would print the secret.
            ("socialaccount.view_socialapp", 403),
            ("sso.change_ssoconnection", 403),
        ):
            with self.subTest(perm=perm):
                self.client.force_login(self.staff_with(perm))
                r = self.client.get(self.url)
                self.assertEqual(r.status_code, status)
                r = self.client.post(
                    self.url, self.form_data(self.app, name="Renamed")
                )
                self.assertEqual(r.status_code, 302 if status == 200 else 403)


@override_settings(WAFFLE_CACHE_PREFIX="sso_tests")
@override_flag("sso", active=True)
class AdminTest(SSOFixtureMixin, TestCase):
    """The SSO admin pages."""

    def setUp(self) -> None:
        super().setUp()
        self.admin_user = UserFactory.create(is_staff=True, is_superuser=True)
        self.client.force_login(self.admin_user)

    def test_view_only_staff_can_open_an_organization(self) -> None:
        """Does the organization page work for staff who can't edit it?"""
        user = UserFactory.create(is_staff=True)
        user.user_permissions.add(
            Permission.objects.get(codename="view_organization")
        )
        self.client.force_login(user)
        r = self.client.get(
            reverse("admin:sso_organization_change", args=[self.org.pk])
        )
        self.assertContains(r, self.org.name)

    def inline_formset(
        self,
        inline_class: type[admin.TabularInline],
        rows: list[dict[str, str]],
    ) -> BaseInlineFormSet:
        """Bind new rows to an inline's formset on the organization page.

        :param inline_class: The inline on OrganizationAdmin.
        :param rows: Field values for each new row.
        :return: The bound formset, as the admin builds it.
        """
        request = RequestFactory().get("/")
        request.user = self.admin_user
        formset_class = inline_class(Organization, admin.site).get_formset(
            request, self.org
        )
        prefix = formset_class.get_default_prefix()
        data = {
            f"{prefix}-TOTAL_FORMS": str(len(rows)),
            f"{prefix}-INITIAL_FORMS": "0",
        }
        for i, row in enumerate(rows):
            for field, value in row.items():
                data[f"{prefix}-{i}-{field}"] = value
        return formset_class(data, instance=self.org, prefix=prefix)

    def test_case_variant_domains_rejected(self) -> None:
        """Are two domains differing only by case refused in one save?"""
        formset = self.inline_formset(
            OrganizationDomainInline,
            [
                {"domain": "Firm.test", "enforcement": Enforcement.OFF},
                {"domain": "firm.test", "enforcement": Enforcement.OFF},
            ],
        )

        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.non_form_errors())

    def test_case_variant_email_exceptions_rejected(self) -> None:
        """Are two exceptions differing only by case refused in one save?"""
        formset = self.inline_formset(
            SSOEmailExceptionInline,
            [{"email": "a@firm.test"}, {"email": "A@firm.test"}],
        )

        self.assertFalse(formset.is_valid())
        self.assertIn(
            "a@firm.test is listed more than once.",
            formset.non_form_errors(),
        )

    def test_inline_rows_saved_lowercased(self) -> None:
        """Are new domains and email exceptions stored lowercased?"""
        for inline_class, row in (
            (
                OrganizationDomainInline,
                {"domain": "Firm.TEST", "enforcement": Enforcement.OFF},
            ),
            (SSOEmailExceptionInline, {"email": "Pat@Firm.TEST"}),
        ):
            with self.subTest(inline=inline_class.__name__):
                formset = self.inline_formset(inline_class, [row])
                self.assertTrue(formset.is_valid(), formset.errors)
                formset.save()

        self.assertTrue(
            OrganizationDomain.objects.filter(domain="firm.test").exists()
        )
        self.assertTrue(
            SSOEmailException.objects.filter(email="pat@firm.test").exists()
        )

    def test_organization_pages_load(self) -> None:
        """Do the organization list and change pages load?"""
        for url in (
            reverse("admin:sso_organization_changelist"),
            reverse("admin:sso_organization_change", args=[self.org.pk]),
        ):
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200)
                self.assertContains(r, self.org.name)

    def test_organization_offers_individual_levels(self) -> None:
        """Does the level dropdown leave out group levels?"""
        r = self.client.get(reverse("admin:sso_organization_add"))
        self.assertContains(r, "CL Membership - Tier 1")
        self.assertNotContains(r, "Group Tier 1 Membership - Small")

    def test_organization_keeps_showing_a_group_level(self) -> None:
        """Is a saved group level still shown, so it can be fixed?"""
        self.org.membership_level = NeonMembershipLevel.GROUP_T1_SMALL
        self.org.save()
        r = self.client.get(
            reverse("admin:sso_organization_change", args=[self.org.pk])
        )
        self.assertContains(r, "Group Tier 1 Membership - Small")

    def test_organization_refuses_group_levels(self) -> None:
        """Does saving an organization refuse a group level?"""
        for level, allowed in (
            (None, True),
            (NeonMembershipLevel.TIER_1, True),
            (NeonMembershipLevel.GROUP_SMALL, False),
            (NeonMembershipLevel.GROUP_T4_UNLIMITED, False),
        ):
            with self.subTest(level=level):
                self.org.membership_level = level
                if allowed:
                    self.org.clean()
                    continue
                with self.assertRaises(ValidationError):
                    self.org.clean()

    def test_seat_count_with_a_domain_search(self) -> None:
        """Is each seat counted once when the search matches two domains?"""
        OrganizationDomainFactory.create(
            organization=self.org, domain=f"mail.{DOMAIN}"
        )
        OrganizationMembershipFactory.create(organization=self.org)

        r = self.client.get(
            reverse("admin:sso_organization_changelist"), {"q": DOMAIN}
        )

        self.assertContains(r, "1 / ")

    def test_connection_shows_idp_urls(self) -> None:
        """Does the organization page list each connection's IdP URLs?"""
        r = self.client.get(
            reverse("admin:sso_organization_change", args=[self.org.pk])
        )

        self.assertContains(
            r, self.connection.get_idp_settings()["Initiate login URI"]
        )

    def test_user_page_lists_memberships(self) -> None:
        """Does the User page show the person's memberships, read-only?"""
        user = UserProfileWithParentsFactory.create().user
        membership = OrganizationMembershipFactory.create(
            organization=self.org, user=user, role=MembershipRole.ADMIN
        )

        r = self.client.get(reverse("admin:auth_user_change", args=[user.pk]))

        self.assertContains(r, self.org.name)
        self.assertContains(r, MembershipRole.ADMIN.label)
        self.assertNotContains(r, 'name="organization_memberships-0-role"')
        self.assertContains(
            r,
            reverse(
                "admin:sso_organizationmembership_change", args=[membership.pk]
            ),
        )

    def test_organization_page_links_to_members(self) -> None:
        """Does the organization page link to its filtered member list?"""
        OrganizationMembershipFactory.create(organization=self.org)

        r = self.client.get(
            reverse("admin:sso_organization_change", args=[self.org.pk])
        )

        self.assertContains(
            r,
            f"{reverse('admin:sso_organizationmembership_changelist')}"
            f"?organization__id__exact={self.org.pk}",
        )
        self.assertContains(r, "1 / ")

    def test_membership_list_filters_and_searches(self) -> None:
        """Can staff narrow members by organization and find them by email?"""
        member = OrganizationMembershipFactory.create(
            organization=self.org,
            user=UserFactory.create(email="pat@acme.test"),
        )
        other = OrganizationMembershipFactory.create()
        url = reverse("admin:sso_organizationmembership_changelist")

        for params in (
            {"organization__id__exact": self.org.pk},
            {"q": "pat@acme.test"},
        ):
            with self.subTest(params=params):
                r = self.client.get(url, params)
                self.assertEqual(r.status_code, 200)
                self.assertContains(r, member.user.username)
                self.assertNotContains(r, other.user.username)

    def test_membership_pages_load(self) -> None:
        """Do the membership add and change pages load?"""
        member = OrganizationMembershipFactory.create(organization=self.org)
        for url in (
            reverse("admin:sso_organizationmembership_add"),
            reverse(
                "admin:sso_organizationmembership_change", args=[member.pk]
            ),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_saving_membership_syncs_throttles(self) -> None:
        """Does editing a membership re-sync the API rates it affects?"""
        member = OrganizationMembershipFactory.create(organization=self.org)
        new_user = UserFactory.create()
        url = reverse(
            "admin:sso_organizationmembership_change", args=[member.pk]
        )
        data = {
            "organization": self.org.pk,
            "role": MembershipRole.MEMBER,
            "source": MembershipSource.SSO,
        }

        for user, expected in (
            (member.user, {member.user}),
            (new_user, {member.user, new_user}),
        ):
            with (
                self.subTest(user=user.username),
                mock.patch("cl.sso.admin.sync_user_throttles") as sync,
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    r = self.client.post(url, {**data, "user": user.pk})
                self.assertEqual(r.status_code, 302)
                self.assertEqual(
                    {c.args[0] for c in sync.call_args_list}, expected
                )

        member.refresh_from_db()
        self.assertFalse(member.has_seat)
        self.assertEqual(member.user, new_user)

    def test_export_members(self) -> None:
        """Does the CSV export list the organization's members?"""
        member = OrganizationMembershipFactory.create(organization=self.org)

        r = self.client.post(
            reverse("admin:sso_organization_changelist"),
            {"action": "export_members", "_selected_action": [self.org.pk]},
        )

        self.assertEqual(r["Content-Type"], "text/csv")
        self.assertIn(member.user.username, r.content.decode())

    def test_export_members_neutralizes_formulas(self) -> None:
        """Can't a member's email run as a formula in a spreadsheet?"""
        OrganizationMembershipFactory.create(
            organization=self.org,
            user=UserFactory.create(email="=1+1@firm.test"),
        )

        r = self.client.post(
            reverse("admin:sso_organization_changelist"),
            {"action": "export_members", "_selected_action": [self.org.pk]},
        )

        self.assertIn(",'=1+1@firm.test,", r.content.decode())

    def test_auth_event_list_queries_dont_grow(self) -> None:
        """Does the audit log page run the same queries for more rows?"""
        url = reverse("admin:sso_authevent_changelist")

        def add_event() -> None:
            AuthEvent.objects.create(
                user=UserFactory.create(),
                connection=self.connection,
                method=AuthMethod.SSO,
                outcome=AuthOutcome.SUCCESS,
                identifier_hash="0" * 64,
            )

        add_event()
        # The SSO middleware checks the session's policy on its first request.
        self.client.get(url)
        with CaptureQueriesContext(connection) as one_row:
            self.client.get(url)
        for _ in range(3):
            add_event()
        with CaptureQueriesContext(connection) as four_rows:
            self.client.get(url)

        self.assertEqual(len(four_rows), len(one_row))

    def test_auth_events_are_read_only(self) -> None:
        """Can't audit records be added, edited or deleted in the admin?"""
        event = AuthEvent.objects.create(
            method=AuthMethod.PASSWORD,
            outcome=AuthOutcome.REFUSED,
            identifier_hash="0" * 64,
        )
        for url in (
            reverse("admin:sso_authevent_add"),
            reverse("admin:sso_authevent_delete", args=[event.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        r = self.client.post(
            reverse("admin:sso_authevent_change", args=[event.pk]),
            {"detail": "edited"},
        )
        self.assertEqual(r.status_code, 403)

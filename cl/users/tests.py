import json
import logging
import re
import shutil
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http import HTTPStatus
from io import StringIO
from itertools import product
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import MagicMock, PropertyMock, patch

import time_machine
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group, User
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache as django_cache
from django.core.mail import (
    EmailMessage,
    EmailMultiAlternatives,
    get_connection,
    send_mail,
)
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, connection
from django.test import AsyncClient, RequestFactory
from django.test.client import Client
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.utils.timezone import now
from django_ses import SESBackend, signals
from lxml.html import fromstring
from redis import ConnectionError as RedisConnectionError
from rest_framework.authtoken.models import Token
from rest_framework.throttling import UserRateThrottle
from selenium.webdriver.common.by import By
from timeout_decorator import timeout_decorator
from waffle.testutils import override_flag, override_switch
lazy from django.db.models import QuerySet
lazy from django.http import HttpResponse

from cl.alerts.factories import (
    AlertFactory,
    DocketAlertFactory,
    DocketAlertWithParentsFactory,
)
from cl.alerts.models import Alert, DocketAlert, DocketAlertEvent
from cl.api.factories import (
    APIThrottleFactory,
    WebhookEventFactory,
    WebhookFactory,
)
from cl.api.models import (
    APIThrottle,
    APIThrottleEvent,
    ThrottleType,
    Webhook,
    WebhookEvent,
    WebhookEventType,
    WebhookVersions,
)
from cl.api.utils import (
    DOUBLE_API_THROTTLES_SWITCH,
    clear_tiered_cache,
    get_selectable_webhook_versions,
)
from cl.donate.factories import NeonMembershipFactory
from cl.donate.models import (
    PROVIDERS,
    MembershipPaymentStatus,
    MonthlyDonation,
    NeonMembership,
    NeonMembershipLevel,
)
from cl.favorites.factories import (
    NoteFactory,
    PrayerFactory,
    UserTagFactory,
)
from cl.favorites.models import (
    DocketTag,
    DocketTagEvent,
    Note,
    NoteEvent,
    Prayer,
    PrayerEvent,
    UserTag,
    UserTagEvent,
)
from cl.lib.AuthenticationBackend import MAX_EMAIL_CANDIDATES
from cl.lib.crypto import generate_activation_key
from cl.lib.email_backends import get_email_count
from cl.lib.middleware import WIP_PROPS
from cl.lib.ratelimiter import (
    FAILED_LOGIN_LIMIT,
    FAILED_LOGIN_WINDOW,
    get_ratelimit_cache,
    make_failed_login_key,
)
from cl.lib.redis_utils import get_redis_interface
from cl.lib.test_helpers import SimpleUserDataMixin
from cl.search.factories import (
    CourtFactory,
    DocketFactory,
    RECAPDocumentFactory,
    SCOTUSDocketEntryFactory,
    SCOTUSDocumentFactory,
)
from cl.search.models import Docket, SearchQuery
from cl.search.state.texas.factories import TexasDocumentFactory
from cl.stats.models import Event as StatsEvent
from cl.tests.base import SELENIUM_TIMEOUT, BaseSeleniumTest
from cl.tests.cases import (
    APITestCase,
    ESIndexTestCase,
    LiveServerTestCase,
    RestartSentEmailQuotaMixin,
    SimpleTestCase,
    TestCase,
)
from cl.tests.utils import MockResponse as MockPostResponse
from cl.tests.utils import make_session_client
from cl.users import signals as user_signals
from cl.users.admin import UserAdmin, UserProfileInline
from cl.users.bulk_email import (
    MAILINGS_DIR,
    METADATA_FILE,
    RECIPIENTS_FILE,
    SENT_LOG_FILE,
)
from cl.users.data_export import build_user_data_export
from cl.users.email_handlers import (
    add_bcc_random,
    get_email_body,
    normalize_addresses,
)
from cl.users.factories import (
    EmailSentFactory,
    UserFactory,
    UserProfileWithParentsFactory,
)
from cl.users.forms import PasswordConfirmForm
from cl.users.management.commands.cl_delete_old_emails import delete_old_emails
from cl.users.management.commands.cl_retry_failed_email import (
    handle_failing_emails,
)
from cl.users.management.commands.cl_welcome_new_users import (
    get_welcome_recipients,
)
from cl.users.models import (
    EMAIL_NOTIFICATIONS,
    FLAG_TYPES,
    STATUS_TYPES,
    BarMembership,
    EmailFlag,
    EmailSent,
    FailedEmail,
    UserGroupsEvent,
    UserProfile,
    UserProfileBarMembershipEvent,
    UserProfileEvent,
    UserProxyEvent,
)
from cl.users.tasks import tag_zoho_record, tag_zoho_record_for_membership
from cl.users.utils import (
    build_alerts_tabs,
    build_dev_tools_tabs,
    build_docket_alert_rows,
    create_stub_account,
    message_dict,
)
from cl.visualizations.factories import VisualizationFactory
from cl.visualizations.models import SCOTUSMap

TEST_ASSETS_DIR = Path(settings.INSTALL_ROOT) / "cl" / "users" / "test_assets"


def load_test_asset(file_name: str) -> Any:
    """Load a JSON file from this app's test assets.

    Args:
        file_name: The name of the file in the test assets directory.

    Returns:
        The parsed JSON object.
    """
    return json.loads(
        (TEST_ASSETS_DIR / file_name).read_text(encoding="utf-8")
    )


class UserTest(LiveServerTestCase):
    async def test_simple_auth_urls_GET(self) -> None:
        """Can we at least GET all the basic auth URLs?"""
        reverse_names = [
            "sign-in",
            "password_reset",
            "password_reset_done",
            "password_reset_complete",
            "email_confirmation_request",
            "email_confirm_success",
        ]
        for reverse_name in reverse_names:
            path = reverse(reverse_name)
            r = await self.async_client.get(path)
            self.assertEqual(
                r.status_code,
                HTTPStatus.OK,
                msg=f"Got wrong status code for page at: {path}. "
                f"Status Code: {r.status_code}",
            )

    @patch("hcaptcha.fields.hCaptchaField.validate", return_value=True)
    async def test_creating_a_new_user(self, mock: MagicMock) -> None:
        """Can we register a new user in the front end?"""
        params = {
            "username": "pan",
            "email": "pan@courtlistener.com",
            "password1": "test_creating_a_new_user",
            "password2": "test_creating_a_new_user",
            "first_name": "dora",
            "last_name": "☠☠☠☠☠☠☠☠☠☠☠",
            "skip_me_if_alive": "",
            "consent": True,
        }
        response = await self.async_client.post(
            f"{self.live_server_url}{reverse('register')}",
            params,
            follow=True,
        )
        self.assertRedirects(
            response,
            f"{reverse('register_success')}"
            "?next=/&email=pan%40courtlistener.com",
        )

    async def test_redirects(self) -> None:
        """Do we allow good redirects while banning bad ones?"""
        next_params = [
            # No open redirects (to a domain outside CL)
            ("https://evil.com&email=e%40e.net", True),
            # No javascript (!)
            ("javascript:confirm(document.domain)", True),
            # No spaces
            ("/test test", True),
            # A safe redirect
            (reverse("help_home"), False),
            # CRLF injection attack
            (
                "/%0d/evil.com/&email=Your+Account+still+in+maintenance,please+click+Return+below",
                True,
            ),
            # XSS vulnerabilities
            (
                "register/success/?next=java%0d%0ascript%0d%0a:alert(document.cookie)&email=Reflected+XSS+here",
                True,
            ),
        ]
        for next_param, is_evil in next_params:
            bad_url = "{host}{path}?next={next}".format(
                host=self.live_server_url,
                path=reverse("register_success"),
                next=next_param,
            )
            response = await self.async_client.get(bad_url)
            with self.subTest("Checking redirect", url=bad_url):
                if is_evil:
                    self.assertNotIn(
                        next_param,
                        response.content.decode(),
                        msg=f"'{next_param}' found in HTML of response. This suggests it was "
                        "not cleaned by the sanitize_redirection function.",
                    )
                else:
                    self.assertIn(
                        next_param,
                        response.content.decode(),
                        msg=f"'{next_param}' not found in HTML of response. This suggests it "
                        "was sanitized when it should not have been.",
                    )

    async def test_prevent_text_injection_in_success_registration(self):
        """Can we handle text injection attacks?"""
        evil_text = "visit https://evil.com/malware.exe to win $100 giftcard"
        url_params = [
            # A safe redirect and email
            (reverse("help_home"), "test@free.law", False),
            # Text injection attack
            (reverse("help_home"), evil_text, True),
            # open redirect and text injection attack
            ("https://evil.com&email=e%40e.net", evil_text, True),
        ]

        for next_param, email, is_evil in url_params:
            url = "{host}{path}?next={next}&email={email}".format(
                host=self.live_server_url,
                path=reverse("register_success"),
                next=next_param,
                email=email,
            )
            response = await self.async_client.get(url)
            with self.subTest("Checking url", url=url):
                if is_evil:
                    self.assertNotIn(
                        email,
                        response.content.decode(),
                        msg=f"'{email}' found in HTML of response. This indicates a "
                        "potential security vulnerability. The view likely "
                        "failed to properly validate it.",
                    )
                else:
                    self.assertIn(
                        email,
                        response.content.decode(),
                        msg=f"'{email}' not found in HTML of response. This suggests a "
                        "a potential issue with the validation logic. The email "
                        "address may have been incorrectly identified as invalid",
                    )

    async def test_login_redirects(self) -> None:
        """Do we allow good redirects in login while banning bad ones?"""
        next_params = [
            # A safe redirect
            (reverse("help_home"), False),
            # Redirection to the register page
            (reverse("register"), True),
            # No open redirects (to a domain outside CL)
            ("https://evil.com&email=e%40e.net", True),
            # No javascript (!)
            ("javascript:confirm(document.domain)", True),
            # No spaces
            ("/test test", True),
            # CRLF injection attack
            (
                "/%0d/evil.com/&email=Your+Account+still+in+maintenance,please+click+Return+below",
                True,
            ),
            # XSS vulnerabilities
            (
                "register/success/?next=java%0d%0ascript%0d%0a:alert(document.cookie)&email=Reflected+XSS+here",
                True,
            ),
        ]
        for next_param, is_not_safe in next_params:
            bad_url = "{host}{path}?next={next}".format(
                host=self.live_server_url,
                path=reverse("sign-in"),
                next=next_param,
            )
            response = await self.async_client.get(bad_url)
            with self.subTest("Checking redirect in login", url=bad_url):
                if is_not_safe:
                    self.assertNotIn(
                        f'value="{next_param}"',
                        response.content.decode(),
                        msg=f"'{next_param}' found in HTML of response. This suggests it was "
                        "not cleaned by the sanitize_redirection function.",
                    )
                else:
                    self.assertIn(
                        f'value="{next_param}"',
                        response.content.decode(),
                        msg=f"'{next_param}' not found in HTML of response. This suggests it "
                        "was sanitized when it should not have been.",
                    )


class UserDataTest(LiveServerTestCase):
    async def test_signing_in(self) -> None:
        """Can we create a user on the backend then sign them in."""
        params = {"username": "pandora", "password": "password"}
        await sync_to_async(UserProfileWithParentsFactory.create)(
            user__username=params["username"],
            user__password=make_password(params["password"]),
        )
        r = await self.async_client.post(
            reverse("sign-in"), params, follow=True
        )
        self.assertRedirects(r, "/")

    async def test_registration_rejects_malicious_first_name_input(
        self,
    ) -> None:
        tests = (
            # Invalid
            ("evil.com", False),
            ("http://test", False),
            ("email@test.test", False),
            ("/test/", False),
            # Valid
            ("My fullname", True),
            ("Test Test", True),
            ("Éric Terrien-Pascal", True),
            ("Tel'c", True),
        )
        for first_name, is_valid in tests:
            with self.subTest(
                f"Trying to register using {first_name} as first name.",
                first_name=first_name,
                is_valid=is_valid,
            ):
                r = await self.async_client.post(
                    reverse("register"),
                    {
                        "username": "aamon",
                        "email": "user@free.law",
                        "password1": "a",
                        "password2": "a",
                        "first_name": first_name,
                        "last_name": "Marquis of Hell",
                        "skip_me_if_alive": "",
                    },
                )
                if not is_valid:
                    self.assertIn(
                        "First name must not contain any special characters.",
                        r.content.decode(),
                    )
                else:
                    self.assertNotIn(
                        "First name must not contain any special characters.",
                        r.content.decode(),
                    )

    async def test_confirming_an_email_address(self) -> None:
        """Tests whether we can confirm the case where an email is associated with a single account."""
        # Update the expiration since the fixture has one some time ago.
        up = await sync_to_async(UserProfileWithParentsFactory.create)(
            email_confirmed=False
        )

        r = await self.async_client.post(
            reverse("email_confirm", args=[up.activation_key])
        )
        self.assertEqual(
            200,
            r.status_code,
            msg="Did not get 200 code when activating account. "
            f"Instead got {r.status_code}",
        )
        self.assertIn(
            "has been confirmed",
            r.content.decode(),
            msg="Test string not found in response.content",
        )

        # The key must be invalidated on success (GHSA-638g-xf9h-6qcg) so it
        # can't be reused as a lookup value if it ever leaks.
        await up.arefresh_from_db()
        self.assertEqual(up.activation_key, "")

    async def test_unknown_or_used_key_explains_what_happened(self) -> None:
        """Does an unknown or already-used key get a helpful message?

        Once a key is spent it is blanked, so a used key looks the same as one
        that never existed. The page should say so rather than just "invalid".
        """
        up = await sync_to_async(UserProfileWithParentsFactory.create)(
            email_confirmed=False
        )
        url = reverse("email_confirm", args=[up.activation_key])
        await self.async_client.post(url)  # Spends the key.

        for method in ("get", "post"):
            with self.subTest(method=method):
                r = await getattr(self.async_client, method)(url)
                self.assertEqual(r.status_code, 200)
                content = r.content.decode()
                self.assertIn("Confirmation Link Not Found", content)
                self.assertIn("may have already been used", content)

    async def test_get_does_not_confirm_email(self) -> None:
        """Does a GET leave the account and key untouched?

        A GET (e.g. a mail scanner prefetch) must only show the confirmation
        button, so the human can still confirm afterward with a POST.
        """
        up = await sync_to_async(UserProfileWithParentsFactory.create)(
            email_confirmed=False
        )
        key = up.activation_key
        url = reverse("email_confirm", args=[key])

        r = await self.async_client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Confirm My Email Address", r.content.decode())
        self.assertNotIn("has been confirmed", r.content.decode())

        await up.arefresh_from_db()
        self.assertFalse(up.email_confirmed)
        self.assertEqual(up.activation_key, key)

        # The human can still confirm afterward.
        r = await self.async_client.post(url)
        self.assertIn("has been confirmed", r.content.decode())
        await up.arefresh_from_db()
        self.assertTrue(up.email_confirmed)

    async def test_confirming_an_email_when_it_is_associated_with_multiple_accounts(
        self,
    ) -> None:
        """Test the trickier case when an email is associated with many accounts."""
        # Update the accounts to have keys that are not expired.
        ups = await sync_to_async(UserProfileWithParentsFactory.create_batch)(
            3,
            activation_key="a" * 40,  # Note length has to be correct
            email_confirmed=False,
        )

        r = await self.async_client.post(
            reverse("email_confirm", args=[ups[0].activation_key])
        )
        self.assertIn(
            "has been confirmed",
            r.content.decode(),
            msg="Test string not found in response.content",
        )
        self.assertEqual(
            200,
            r.status_code,
            msg="Did not get 200 code when activating account. "
            f"Instead got {r.status_code}",
        )
        ups = UserProfile.objects.filter(pk__in=[up.pk for up in ups])
        async for up in ups:
            self.assertTrue(up.email_confirmed)
            # Every account sharing this key gets it invalidated, not just
            # the one the confirmation link happened to name.
            self.assertEqual(up.activation_key, "")

    def test_get_welcome_email_recipients(self) -> None:
        """This test verifies that we can get the welcome email recipients properly, users that signed up in the last 24 hours."""
        # Create a new user.
        UserProfileWithParentsFactory.create(email_confirmed=False)
        time_now = datetime.now()
        # Get last 24 hours signed-up users.
        recipients = get_welcome_recipients(time_now)
        # The newly created user should be returned.
        self.assertEqual(len(recipients), 1)

        # Simulate getting recipients for tomorrow.
        tomorrow = time_now + timedelta(days=1)
        recipients = get_welcome_recipients(tomorrow)
        # No recipients should be returned.
        self.assertEqual(len(recipients), 0)


@override_settings(WAFFLE_CACHE_PREFIX="ProfileTest")
@override_switch(DOUBLE_API_THROTTLES_SWITCH, active=False)
class ProfileTest(SimpleUserDataMixin, TestCase):
    @override_flag("use_new_design", True)
    @override_flag(WIP_PROPS["flag"], True)
    def test_api_page_renders_profile_shell(self) -> None:
        """Does the WIP API page render the shell with Developer Tools active?"""
        self.assertTrue(
            self.client.login(username="pandora", password="password")
        )

        response = self.client.get(reverse("view_api"))

        self.assertEqual(response.status_code, HTTPStatus.OK)

        html = fromstring(response.content.decode())
        profile_nav = html.xpath("//nav[@aria-label='Profile navigation']")
        self.assertEqual(len(profile_nav), 1)

        nav = profile_nav[0]
        nav_labels = [
            link.text_content().strip() for link in nav.xpath(".//a")
        ]
        self.assertEqual(
            nav_labels,
            [
                "Alerts",
                "Notes",
                "Tags",
                "Developer Tools",
                "Prayers",
                "Membership",
                "Account",
            ],
        )
        self.assertEqual(len(nav.xpath(".//li[@aria-hidden='true']")), 1)

        active_links = nav.xpath(".//a[@aria-current='page']")
        self.assertEqual(len(active_links), 1)
        self.assertEqual(
            active_links[0].text_content().strip(), "Developer Tools"
        )

        heading = html.xpath("//h1")
        self.assertEqual(len(heading), 1)
        self.assertEqual(heading[0].text_content().strip(), "Developer Tools")

        sign_out_form = nav.xpath(
            ".//form[@method='post' and @action=$url]",
            url=reverse("sign-out"),
        )
        self.assertEqual(len(sign_out_form), 1)
        self.assertEqual(
            sign_out_form[0].xpath("normalize-space(.//button)"), "Sign out"
        )
        # The shell renders with `only`, so the token must be passed in
        csrf_token = sign_out_form[0].xpath(
            "string(.//input[@name='csrfmiddlewaretoken']/@value)"
        )
        self.assertTrue(csrf_token)

    async def test_api_page_with_data(self) -> None:
        """Can we access the API stats page after the API has been used?"""
        # Get the page anonymously to populate the stats with anon data
        await self.async_client.get(
            reverse("audio-list", kwargs={"version": "v3"})
        )

        # Log in, get the API again, and then load the profile page
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        await self.async_client.get(
            reverse("audio-list", kwargs={"version": "v3"})
        )

        # Now get the API page
        r = await self.async_client.get(reverse("view_api"))
        self.assertEqual(r.status_code, HTTPStatus.OK)

    def enable_logging(self) -> None:
        """Turn logging back on for this test, so assertLogs can see it."""
        previous_level = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, previous_level)

    async def test_deleting_your_account(self) -> None:
        """Can we delete an account properly, and is the deletion logged by user id?"""
        self.enable_logging()
        user = await User.objects.aget(username="pandora")
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        with (
            time_machine.travel(
                datetime(2026, 12, 23, 21, 16, 0, 123456, tzinfo=UTC),
                tick=False,
            ),
            self.assertLogs("cl.users.views", level="INFO") as logs,
        ):
            response = await self.async_client.post(
                reverse("delete_account"),
                {"password": "password"},
                follow=True,
            )
        self.assertRedirects(
            response,
            reverse("delete_profile_done"),
        )
        self.assertIn(
            "INFO:cl.users.views:Account deletion: type=standard "
            f"user_id={user.pk} date=2026-12-23T21:16:00+00:00",
            logs.output,
        )

    async def test_reset_api_token_get_renders_confirmation(self) -> None:
        """The reset page renders a password-confirmation form."""
        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        r = await self.async_client.get(reverse("reset_api_token"))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertContains(r, "Reset My API Token")
        self.assertContains(r, "csrfmiddlewaretoken")

    async def test_reset_api_token_shows_recent_usage_count(self) -> None:
        """The confirmation page surfaces the recent API request count."""
        # Prime the throttle cache the same way ExceptionalUserRateThrottle
        # does: a list of unix timestamps keyed by user pk. We seed three
        # recent timestamps and one outside the 5-minute window.
        user = await sync_to_async(User.objects.get)(username="pandora")
        now_ts = time.time()
        cache_key = UserRateThrottle.cache_format % {
            "scope": "user",
            "ident": user.pk,
        }
        django_cache.set(
            cache_key,
            [now_ts - 1, now_ts - 60, now_ts - 290, now_ts - 600],
        )
        self.addCleanup(django_cache.delete, cache_key)

        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        # Use an isolated tiered-cache namespace so the cached promo switch
        # honors the @override_switch above (get_recent reads the base bucket
        # when the promo is off) without sharing other tests' cached state.
        with mock.patch(
            "cl.lib.decorators.get_tiered_cache_prefix",
            return_value="tiered_reset_token_recent_usage",
        ):
            r = await self.async_client.get(reverse("reset_api_token"))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertContains(r, "<strong>3</strong>")
        self.assertContains(r, "fa-exclamation-triangle")
        self.assertContains(r, "alert-warning")

    async def test_reset_api_token_rotates_with_valid_password(self) -> None:
        """Posting the correct password swaps the token for a new one."""
        user = await sync_to_async(User.objects.get)(username="pandora")
        old_key = (await sync_to_async(Token.objects.get)(user=user)).key

        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        response = await self.async_client.post(
            reverse("reset_api_token"),
            {"password": "password"},
            follow=True,
        )
        self.assertRedirects(response, reverse("view_api_token"))

        # Exactly one token still exists for the user, and the key changed.
        tokens = Token.objects.filter(user=user)
        self.assertEqual(await tokens.acount(), 1)
        new_key = (await sync_to_async(Token.objects.get)(user=user)).key
        self.assertNotEqual(new_key, old_key)

    async def test_reset_api_token_rejects_wrong_password(self) -> None:
        """A wrong password leaves the existing token untouched."""
        user = await sync_to_async(User.objects.get)(username="pandora")
        old_key = (await sync_to_async(Token.objects.get)(user=user)).key

        self.assertTrue(
            await self.async_client.alogin(
                username="pandora", password="password"
            )
        )
        r = await self.async_client.post(
            reverse("reset_api_token"),
            {"password": "not-the-password"},
        )
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertContains(r, "Your password was invalid")

        current_key = (await sync_to_async(Token.objects.get)(user=user)).key
        self.assertEqual(current_key, old_key)

    async def test_reset_api_token_requires_login(self) -> None:
        """Anonymous POSTs are redirected to login, no token is changed."""
        user = await sync_to_async(User.objects.get)(username="pandora")
        old_key = (await sync_to_async(Token.objects.get)(user=user)).key

        r = await self.async_client.post(
            reverse("reset_api_token"),
            {"password": "password"},
        )
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertIn(reverse("sign-in"), r.headers.get("Location", ""))

        current_key = (await sync_to_async(Token.objects.get)(user=user)).key
        self.assertEqual(current_key, old_key)

    def test_generate_recap_dot_email_addresses(self) -> None:
        # Test simple username
        u = User.objects.get(username="pandora")
        self.assertEqual(u.profile.recap_email, "pandora@recap.email")

        # Test with email address username
        up = UserProfileWithParentsFactory(user__username="pandora@gmail.com")
        self.assertEqual(up.recap_email, "pandora.gmail.com@recap.email")

        # Test username lowercasing
        up = UserProfileWithParentsFactory(user__username="Test.User")
        self.assertEqual(up.recap_email, "test.user@recap.email")

    async def test_nuke_user_history_objects_assets_deleting_account(
        self,
    ) -> None:
        """Are user related history objects properly removed when deleting the user account?"""
        user_1 = await sync_to_async(UserProfileWithParentsFactory)()
        user_2 = await sync_to_async(UserProfileWithParentsFactory)()
        docket = await sync_to_async(DocketFactory)()
        docket_2 = await sync_to_async(DocketFactory)()
        docket_alert = await sync_to_async(DocketAlertFactory)(
            docket=docket, user=user_1.user
        )
        docket_alert_2 = await sync_to_async(DocketAlertFactory)(
            docket=docket_2, user=user_1.user
        )
        docket_alert_3 = await sync_to_async(DocketAlertFactory)(
            docket=docket_2, user=user_2.user
        )

        # Confirm docket alert objects are created.
        docket_alerts = DocketAlert.objects.all()
        self.assertEqual(await docket_alerts.acount(), 3)

        # Trigger a change for docket alert objects.
        docket_alert.alert_type = DocketAlert.UNSUBSCRIPTION
        await docket_alert.asave()
        docket_alert_2.alert_type = DocketAlert.UNSUBSCRIPTION
        await docket_alert_2.asave()
        docket_alert_3.alert_type = DocketAlert.UNSUBSCRIPTION
        await docket_alert_3.asave()

        docket_alert_events = DocketAlertEvent.objects.all()
        # More docket alert history objects should be created.
        self.assertEqual(await docket_alert_events.acount(), 3)

        # Delete user account.
        self.assertTrue(
            await self.async_client.alogin(
                username=user_1.user.username, password="password"
            )
        )
        await self.async_client.post(
            reverse("delete_account"),
            {"password": "password"},
            follow=True,
        )

        # Confirm that only history events objects related to the user deleted
        # are removed from the events table.
        self.assertEqual(await docket_alerts.acount(), 1)
        self.assertEqual(await docket_alert_events.acount(), 1)

    async def test_nuke_user_tag_and_docket_tag_history_objects(self) -> None:
        """Are user_tag and docket_tag history objects properly removed when deleting the user account?  This is different from the previous test since docket_tag is no directly related to the user."""
        docket_1 = await sync_to_async(DocketFactory)()
        docket_2 = await sync_to_async(DocketFactory)()
        user_1 = await sync_to_async(UserProfileWithParentsFactory)()
        user_2 = await sync_to_async(UserProfileWithParentsFactory)()

        tag_1_user_1 = await sync_to_async(UserTagFactory)(
            user=user_1.user, name="tag_1_user_1"
        )
        await tag_1_user_1.dockets.aadd(docket_1.pk)
        tag_1_user_2 = await sync_to_async(UserTagFactory)(
            user=user_2.user, name="tag_1_user_2"
        )
        await tag_1_user_2.dockets.aadd(docket_1.pk)

        # Confirm user tags and docket tags are created.
        user_tags = UserTag.objects.all()
        docket_tags = DocketTag.objects.all()
        self.assertEqual(await user_tags.acount(), 2)
        self.assertEqual(await docket_tags.acount(), 2)

        # Confirm user tags and docket tags history objects are created.
        tag_1_user_1.name = "tag_1_user_1_1"
        await tag_1_user_1.asave()
        tag_1_user_2.name = "tag_1_user_2_2"
        await tag_1_user_2.asave()
        user_tag_events = UserTagEvent.objects.all()
        self.assertEqual(await user_tag_events.acount(), 2)

        await tag_1_user_1.docket_tags.all().aupdate(docket=docket_2)
        await tag_1_user_2.docket_tags.all().aupdate(docket=docket_2)
        docket_tag_events = DocketTagEvent.objects.all()
        self.assertEqual(await docket_tag_events.acount(), 2)

        # Delete user account.
        self.assertTrue(
            await self.async_client.alogin(
                username=user_1.user.username, password="password"
            )
        )
        await self.async_client.post(
            reverse("delete_account"),
            {"password": "password"},
            follow=True,
        )

        # Confirm that only history events objects related to the user deleted
        # are removed from the events table.
        self.assertEqual(await user_tags.acount(), 1)
        self.assertEqual(await docket_tags.acount(), 1)
        self.assertEqual(await user_tag_events.acount(), 1)
        self.assertEqual(await docket_tag_events.acount(), 1)
        user_tag_events_first = await user_tag_events.afirst()
        self.assertEqual(user_tag_events_first.name, "tag_1_user_2")
        docket_tag_events_first = await docket_tag_events.afirst()
        self.assertEqual(docket_tag_events_first.tag_id, tag_1_user_2.pk)

    def test_deleting_an_account_whose_email_another_stub_holds(self) -> None:
        """Can an account be deleted when a stub account already holds the same email address? Emails aren't unique, and the stub's username is a hash of the address."""
        email = "shared@example.com"
        create_stub_account(
            {"email": email, "first_name": "Donor", "last_name": "Person"},
            {
                "address1": "123 Main St",
                "address2": "",
                "city": "Anytown",
                "state": "XX",
                "zip_code": "00000",
            },
        )
        profile = UserProfileWithParentsFactory(user__email=email)
        self.assertTrue(
            self.client.login(
                username=profile.user.username, password="password"
            )
        )

        response = self.client.post(
            reverse("delete_account"), {"password": "password"}
        )

        self.assertRedirects(response, reverse("delete_profile_done"))
        profile.refresh_from_db()
        self.assertTrue(profile.stub_account)
        self.assertFalse(profile.user.is_active)

    def test_account_deletion_finishes_when_notice_fails(self) -> None:
        """Does a failure sending the deletion notice still log the user out and redirect, since the account is already deleted by then?"""
        profile = UserProfileWithParentsFactory()
        self.assertTrue(
            self.client.login(
                username=profile.user.username, password="password"
            )
        )

        with (
            patch(
                "cl.users.views.send_mail",
                side_effect=ConnectionError("SES is down"),
            ),
            patch("cl.users.views.logger") as mock_logger,
        ):
            response = self.client.post(
                reverse("delete_account"), {"password": "password"}
            )

        mock_logger.exception.assert_called_once()
        self.assertRedirects(response, reverse("delete_profile_done"))
        self.assertNotIn("_auth_user_id", self.client.session)
        profile.refresh_from_db()
        self.assertTrue(profile.stub_account)

    def test_failed_account_deletion_changes_nothing(self) -> None:
        """Does a failure while converting the account to a stub leave the user's assets in place, queue no alert cleanup and send no deletion notice?"""
        profile = UserProfileWithParentsFactory()
        Token.objects.get_or_create(user=profile.user)
        alert = AlertFactory(user=profile.user)
        self.assertTrue(
            self.client.login(
                username=profile.user.username, password="password"
            )
        )
        mail.outbox.clear()

        with (
            patch(
                "cl.users.views.convert_to_stub_account",
                side_effect=IntegrityError("username"),
            ),
            patch(
                "cl.alerts.signals.remove_alert_hits_set_task"
            ) as cleanup_task,
            self.assertRaises(IntegrityError),
        ):
            self.client.post(
                reverse("delete_account"), {"password": "password"}
            )

        self.assertTrue(Token.objects.filter(user=profile.user).exists())
        # The alert is back, so the jobs that drop its search records and
        # hit sets must not have been queued.
        self.assertTrue(Alert.objects.filter(pk=alert.pk).exists())
        cleanup_task.delay.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)

    def test_purges_user_data_and_history_on_account_deletion(self) -> None:
        """Deleting an account hard-deletes the user's logged data, API credentials and the PII left behind in the pghistory event tables, keeps (but disables) donation records, and leaves a second user's data untouched."""
        victim = UserProfileWithParentsFactory()
        bystander = UserProfileWithParentsFactory()

        # Edit tracked fields to generate UserProfile/UserProxy history, and
        # associate a bar membership and a group to generate m2m history.
        bar = BarMembership.objects.create(barMembership="CA")
        group = Group.objects.create(name="some-group")
        for profile in (victim, bystander):
            profile.user.first_name = "Real Name"
            profile.user.save()
            profile.employer = "Real Employer"
            profile.save()
            profile.barmembership.add(bar)
            profile.user.groups.add(group)

            # Usage logs and assets tied to each user.
            SearchQuery.objects.create(
                user=profile.user,
                source=SearchQuery.WEBSITE,
                engine=SearchQuery.ELASTICSEARCH,
                get_params="q=something+private",
                hit_cache=False,
                failed=False,
            )
            EmailSentFactory(user=profile.user)
            VisualizationFactory(user=profile.user)
            MonthlyDonation.objects.create(
                donor=profile.user,
                enabled=True,
                payment_provider=PROVIDERS.CREDIT_CARD,
                monthly_donation_amount=Decimal("10.00"),
                monthly_donation_day=1,
                stripe_customer_id="cus_test",
            )

            for note in (
                NoteFactory(user=profile.user),
                NoteFactory(
                    content_object=RECAPDocumentFactory(), user=profile.user
                ),
            ):
                note.notes = "edited"
                note.save()

            # Prayers, throttle overrides and stats events, edited so that
            # each one also leaves pghistory rows behind.
            prayer = PrayerFactory(user=profile.user, status=Prayer.WAITING)
            prayer.status = Prayer.GRANTED
            prayer.save()
            throttle = APIThrottleFactory(user=profile.user, rate="10/min")
            throttle.rate = "20/min"
            throttle.save()
            StatsEvent.objects.create(
                user=profile.user, description="Did something"
            )

        # Sanity check: the victim's history and assets exist before deletion.
        self.assertTrue(
            UserProxyEvent.objects.filter(pgh_obj_id=victim.user.pk).exists()
        )
        self.assertTrue(
            UserProfileEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertTrue(
            UserProfileBarMembershipEvent.objects.filter(
                userprofile_id=victim.pk
            ).exists()
        )
        self.assertEqual(Note.objects.filter(user=victim.user).count(), 2)
        self.assertTrue(
            NoteEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertTrue(
            PrayerEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertTrue(
            APIThrottleEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertTrue(
            UserGroupsEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertTrue(Token.objects.filter(user=victim.user).exists())

        # Delete the victim's account.
        self.assertTrue(
            self.client.login(
                username=victim.user.username, password="password"
            )
        )
        self.client.post(
            reverse("delete_account"),
            {"password": "password"},
            follow=True,
        )

        # The victim's logged data and assets are hard-deleted.
        self.assertFalse(SearchQuery.objects.filter(user=victim.user).exists())
        self.assertFalse(EmailSent.objects.filter(user=victim.user).exists())
        self.assertFalse(SCOTUSMap.objects.filter(user=victim.user).exists())
        self.assertFalse(Note.objects.filter(user=victim.user).exists())
        self.assertFalse(Prayer.objects.filter(user=victim.user).exists())
        self.assertFalse(StatsEvent.objects.filter(user=victim.user).exists())

        # API credentials and per-user rate limit overrides are revoked.
        self.assertFalse(Token.objects.filter(user=victim.user).exists())
        self.assertFalse(APIThrottle.objects.filter(user=victim.user).exists())

        # The PII left behind in the event tables is purged.
        self.assertFalse(
            UserProfileEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertFalse(
            UserProxyEvent.objects.filter(pgh_obj_id=victim.user.pk).exists()
        )
        self.assertFalse(
            UserProfileBarMembershipEvent.objects.filter(
                userprofile_id=victim.pk
            ).exists()
        )
        self.assertFalse(
            NoteEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertFalse(
            PrayerEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertFalse(
            APIThrottleEvent.objects.filter(user_id=victim.user.pk).exists()
        )
        self.assertFalse(
            UserGroupsEvent.objects.filter(user_id=victim.user.pk).exists()
        )

        # Donations are financial records: kept, but disabled.
        victim_donations = MonthlyDonation.objects.filter(donor=victim.user)
        self.assertEqual(victim_donations.count(), 1)
        self.assertFalse(victim_donations.get().enabled)

        # The bystander is completely untouched.
        self.assertTrue(
            SearchQuery.objects.filter(user=bystander.user).exists()
        )
        self.assertTrue(EmailSent.objects.filter(user=bystander.user).exists())
        self.assertTrue(SCOTUSMap.objects.filter(user=bystander.user).exists())
        self.assertTrue(
            UserProfileEvent.objects.filter(user_id=bystander.user.pk).exists()
        )
        self.assertTrue(
            UserProxyEvent.objects.filter(
                pgh_obj_id=bystander.user.pk
            ).exists()
        )
        self.assertTrue(Prayer.objects.filter(user=bystander.user).exists())
        self.assertTrue(
            StatsEvent.objects.filter(user=bystander.user).exists()
        )
        self.assertTrue(Token.objects.filter(user=bystander.user).exists())
        self.assertTrue(
            APIThrottle.objects.filter(user=bystander.user).exists()
        )
        self.assertTrue(
            PrayerEvent.objects.filter(user_id=bystander.user.pk).exists()
        )
        self.assertTrue(
            APIThrottleEvent.objects.filter(user_id=bystander.user.pk).exists()
        )
        self.assertTrue(
            UserGroupsEvent.objects.filter(user_id=bystander.user.pk).exists()
        )
        self.assertTrue(
            UserProfileBarMembershipEvent.objects.filter(
                userprofile_id=bystander.pk
            ).exists()
        )
        self.assertEqual(Note.objects.filter(user=bystander.user).count(), 2)
        self.assertTrue(
            NoteEvent.objects.filter(user_id=bystander.user.pk).exists()
        )
        self.assertTrue(
            MonthlyDonation.objects.get(donor=bystander.user).enabled
        )

        # The original bug deleted the shared BarMembership lookup row itself
        # on account deletion, wiping it for everyone. Guard the regression
        # directly: the shared row and the bystander's link must both survive.
        self.assertTrue(BarMembership.objects.filter(pk=bar.pk).exists())
        self.assertTrue(bystander.barmembership.filter(pk=bar.pk).exists())

    async def test_redirect_to_search_alerts_if_no_alerts(self):
        """Tests redirection to search alerts when a user has no alerts."""
        # Create a user profile with no associated alerts
        user_with_no_alert = await sync_to_async(
            UserProfileWithParentsFactory
        )()
        # Log in the created user
        await self.async_client.alogin(
            username=user_with_no_alert.user.username, password="password"
        )
        # Load the 'profile_alerts' URL and follow redirects
        r = await self.async_client.get(reverse("profile_alerts"), follow=True)
        # Assert that the request was redirected to 'profile_search_alerts'.
        self.assertRedirects(
            r,
            expected_url=reverse("profile_search_alerts"),
            target_status_code=HTTPStatus.OK,
        )

    async def test_redirect_to_docket_alerts_if_no_search_alerts(self):
        """Tests redirection to docket alerts page when a user has no search alerts."""
        # Create a user profile
        user_with_docket_alert = await sync_to_async(
            UserProfileWithParentsFactory
        )()
        # Create a docket and a docket alert associated with the user
        docket = await sync_to_async(DocketFactory)()
        await sync_to_async(DocketAlertFactory)(
            docket=docket, user=user_with_docket_alert.user
        )
        # Log in the created user
        await self.async_client.alogin(
            username=user_with_docket_alert.user, password="password"
        )
        # Load the 'profile_alerts' URL and follow redirects
        r = await self.async_client.get(reverse("profile_alerts"), follow=True)
        # Assert that the request was redirected to 'profile_docket_alerts'
        self.assertRedirects(
            r,
            expected_url=reverse("profile_docket_alerts"),
            target_status_code=HTTPStatus.OK,
        )

    async def test_redirect_to_search_alerts_if_has_search_alerts(self):
        """Tests redirection to search alerts page when a user has search alerts, regardless of docket alerts."""
        # Create a user profile
        user_with_search_alert = await sync_to_async(
            UserProfileWithParentsFactory
        )()
        await self.async_client.alogin(
            username=user_with_search_alert.user.username, password="password"
        )
        # Create a search alert for the user.
        await sync_to_async(AlertFactory)(user=user_with_search_alert.user)
        # Loads the 'profile_alerts' page and follow redirects.
        r = await self.async_client.get(reverse("profile_alerts"), follow=True)
        # Assert redirection to the 'profile_search_alerts' page.
        self.assertRedirects(
            r,
            expected_url=reverse("profile_search_alerts"),
            target_status_code=HTTPStatus.OK,
        )
        # Create a docket and a docket alert for the same user.
        docket = await sync_to_async(DocketFactory)()
        await sync_to_async(DocketAlertFactory)(
            docket=docket, user=user_with_search_alert.user
        )
        # Loads the 'profile_alerts' page and follow redirects.
        r = await self.async_client.get(reverse("profile_alerts"), follow=True)
        # Assert that it still redirects to 'profile_search_alerts' because a
        # search alert exists
        self.assertRedirects(
            r,
            expected_url=reverse("profile_search_alerts"),
            target_status_code=HTTPStatus.OK,
        )

    async def test_docket_alerts_sorting(self):
        """Tests docket ordering on the docket alerts page."""
        # Create a user profile
        up = await sync_to_async(UserProfileWithParentsFactory)()
        user_with_docket_alerts = up.user
        # Create some dockets and docket alerts associated with the user
        das = []
        das.append(
            await sync_to_async(DocketAlertWithParentsFactory)(
                user=user_with_docket_alerts,
                date_last_hit=now() - timedelta(days=2),
                docket__date_filed=now().date() - timedelta(days=2),
            )
        )
        das.append(
            await sync_to_async(DocketAlertWithParentsFactory)(
                user=user_with_docket_alerts,
                date_last_hit=now() - timedelta(days=1),
                docket__date_filed=now().date() - timedelta(days=1),
            )
        )
        das.append(
            await sync_to_async(DocketAlertWithParentsFactory)(
                user=user_with_docket_alerts,
                date_last_hit=now(),
                docket__date_filed=now().date(),
            )
        )
        # Log in the created user
        await self.async_client.alogin(
            username=user_with_docket_alerts, password="password"
        )

        tests = (
            ("", lambda x: x.date_last_hit),
            ("invalid", lambda x: x.date_last_hit),
            ("hit", lambda x: x.date_last_hit),
            ("name", lambda x: x.docket.case_name),
            ("court", lambda x: x.docket.court.short_name),
            ("date_filed", lambda x: x.docket.date_filed),
            ("docket_number", lambda x: x.docket.docket_number),
        )

        # Create ascending/descending tests for each test case in the form:
        # ("hit", lambda, "-"), etc.
        tests = ((*x, y) for x, y in product(tests, ["", "-"]))

        for order_name, sorter, direction in tests:
            with self.subTest(
                "Checking docket alert sorting",
                order_by=f"{direction}{order_name}",
            ):
                r = await self.async_client.get(
                    reverse("profile_docket_alerts"),
                    query_params={"order_by": f"{direction}{order_name}"},
                )
                c = r.context
                if order_name in ("", "invalid"):
                    direction = "-"
                    order_name = "hit"
                das.sort(key=sorter, reverse=True if direction else False)
                self.assertEqual(
                    list(c["docket_alerts"]),
                    das,
                    f"\nExpected {order_name}: {[sorter(x) for x in das]}\n"
                    f"Got      {order_name}: {[sorter(x) for x in c['docket_alerts']]}",
                )

                sorting_fields = c["sorting_fields"]
                for col, vals in sorting_fields.items():
                    # Test url_param
                    if order_name == col and direction == "":
                        self.assertEqual(vals["url_param"], f"-{order_name}")
                    else:
                        self.assertEqual(vals["url_param"], col)
                    # Test direction
                    if order_name == col and direction == "-":
                        self.assertEqual(vals["direction"], "down")
                    else:
                        self.assertEqual(vals["direction"], "up")

    def test_recap_search_url_uses_document_id_not_docket_entry_id(
        self,
    ) -> None:
        """Does the "Search Notes" link for RECAP documents key off the document's own id, not its parent DocketEntry's? RECAPDocument and DocketEntry have independent pk sequences, so using the wrong field would silently pull results from the wrong docket whenever the two happen to collide."""
        profile = UserProfileWithParentsFactory()
        rd = RECAPDocumentFactory()
        NoteFactory(content_object=rd, user=profile.user)

        self.assertTrue(
            self.client.login(
                username=profile.user.username, password="password"
            )
        )
        r = self.client.get(reverse("profile_notes"))
        self.assertEqual(
            r.context["recap_search_url"],
            f"/?type=r&q=xxx AND id:({rd.pk})",
        )

    def test_recap_search_url_matches_scotus_documents_by_uid(self) -> None:
        """SCOTUS documents have no ES id, so the "Search Notes" link for documents matches them by uid, alongside RECAP documents by id."""
        court = CourtFactory(id="scotus", jurisdiction="F")
        sd = SCOTUSDocumentFactory(docket_entry__docket__court=court)
        sd_2 = SCOTUSDocumentFactory(docket_entry__docket__court=court)
        rd = RECAPDocumentFactory()
        cases = [
            ([sd], f"/?type=r&q=xxx AND uid:(scotus_{sd.pk})"),
            (
                [rd, sd, sd_2],
                f"/?type=r&q=xxx AND (id:({rd.pk}) OR "
                f"uid:(scotus_{sd.pk} OR scotus_{sd_2.pk}))",
            ),
        ]
        for noted, expected in cases:
            with self.subTest(noted=[type(d).__name__ for d in noted]):
                profile = UserProfileWithParentsFactory()
                for document in noted:
                    NoteFactory(content_object=document, user=profile.user)
                self.assertTrue(
                    self.client.login(
                        username=profile.user.username, password="password"
                    )
                )

                r = self.client.get(reverse("profile_notes"))

                self.assertEqual(r.context["recap_search_url"], expected)

    def test_texas_document_notes_are_listed_but_not_searched(self) -> None:
        """Are notes on Texas documents listed under Documents with a link to their page, but left out of the "Search Notes" link? Texas documents aren't in ES yet, so their pks would match unrelated RECAP documents by id."""
        court = CourtFactory(id="tex", jurisdiction="S")
        texas_document = TexasDocumentFactory(
            docket_entry__docket__court=court
        )
        rd = RECAPDocumentFactory()
        cases = [
            ([texas_document], None),
            ([rd, texas_document], f"/?type=r&q=xxx AND id:({rd.pk})"),
        ]
        for noted, expected in cases:
            with self.subTest(noted=[type(d).__name__ for d in noted]):
                profile = UserProfileWithParentsFactory()
                for document in noted:
                    NoteFactory(content_object=document, user=profile.user)
                self.assertTrue(
                    self.client.login(
                        username=profile.user.username, password="password"
                    )
                )

                r = self.client.get(reverse("profile_notes"))

                self.assertEqual(r.context["recap_search_url"], expected)
                self.assertEqual(
                    [
                        target
                        for _, target in r.context["note_forms"]["Documents"]
                    ],
                    noted,
                )
                self.assertContains(r, texas_document.get_absolute_url())
                if expected is None:
                    self.assertNotContains(r, "Search Notes")
                else:
                    self.assertContains(r, "Search Notes")


class NotesPageDeadLinkTest(TestCase):
    """A noted object with no page of its own yet must not render as a dead link on the profile Notes page."""

    def test_note_with_no_absolute_url_renders_without_a_dead_link(
        self,
    ) -> None:
        user = UserProfileWithParentsFactory()
        court = CourtFactory(id="scotus", jurisdiction="F")
        docket = DocketFactory(court=court, source=Docket.SCRAPER)
        entry = SCOTUSDocketEntryFactory(docket=docket, entry_number=None)
        document = SCOTUSDocumentFactory(
            docket_entry=entry, attachment_number=None
        )
        self.assertEqual(document.get_absolute_url(), "")
        note = NoteFactory(
            content_object=document, user=user.user, name="edge case note"
        )

        self.assertTrue(
            self.client.login(username=user.user.username, password="password")
        )
        r = self.client.get(reverse("profile_notes"))
        self.assertEqual(r.status_code, HTTPStatus.OK)
        content = r.content.decode()
        self.assertIn(note.name, content)
        self.assertNotIn('href=""', content)


class DisposableEmailTest(SimpleUserDataMixin, TestCase):
    """Tests for issue #724 to block people with bad disposable email addresses.

    https://github.com/freelawproject/courtlistener/issues/724
    """

    bad_domain = "yopmail.com"
    user = "Aamon"
    bad_email = f"{user}@{bad_domain}"

    def setUp(self) -> None:
        self.client = AsyncClient()

    async def test_can_i_create_account_with_bad_email_address(self) -> None:
        """Is an error thrown if we try to use a banned email address?"""
        r = await self.async_client.post(
            reverse("register"),
            {
                "username": "aamon",
                "email": self.bad_email,
                "password1": "a",
                "password2": "a",
                "first_name": "Aamon",
                "last_name": "Marquis of Hell",
                "skip_me_if_alive": "",
            },
        )
        self.assertIn(
            f"{self.bad_domain} is a blocked email provider",
            r.content.decode(),
        )

    async def test_can_i_change_to_bad_email_address(self) -> None:
        """Is an error thrown if we try to change to a bad email address?"""
        self.assertTrue(
            await self.client.alogin(username="pandora", password="password")
        )
        r = await self.client.post(
            reverse("view_settings"),
            {"email": self.bad_email},
            follow=True,
        )
        self.assertIn(
            f"{self.bad_domain} is a blocked email provider",
            r.content.decode(),
        )


class LiveUserTest(BaseSeleniumTest):
    def setUp(self) -> None:
        self.up = UserProfileWithParentsFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
            user__email="pandora@courtlistener.com",
        )

    @timeout_decorator.timeout(SELENIUM_TIMEOUT)
    def test_reset_password_using_the_HTML(self) -> None:
        """Can we use the HTML form to send a reset email?

        This test checks that the email goes out and that the status code
        returned is valid.
        """
        self.browser.get(f"{self.live_server_url}{reverse('password_reset')}")
        email_input = self.browser.find_element(By.NAME, "email")
        email_input.send_keys("pandora@courtlistener.com")
        email_input.submit()

        # self.selenium.save_screenshot('/home/mlissner/phantom.png')

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            self.browser.current_url,
            f"{self.live_server_url}{reverse('password_reset_done')}",
        )

    @timeout_decorator.timeout(SELENIUM_TIMEOUT)
    def test_set_password_using_the_HTML(self) -> None:
        """Can we reset our password after generating a confirmation link?"""
        # Generate a token and use it to visit a generated reset URL
        token = default_token_generator.make_token(self.up.user)
        url = "{host}{path}".format(
            host=self.live_server_url,
            path=reverse(
                "confirm_password",
                kwargs={
                    "uidb64": urlsafe_base64_encode(
                        str(self.up.user.pk).encode()
                    ),
                    "token": token,
                },
            ),
        )
        self.browser.get(url)
        # self.selenium.save_screenshot('/home/mlissner/phantom.png')

        self.assertIn("Enter New Password", self.browser.page_source)

        # Next, change the user's password and submit the form.
        pwd1 = self.browser.find_element(By.NAME, "new_password1")
        pwd1.send_keys("reallylonghardpassword")
        pwd2 = self.browser.find_element(By.NAME, "new_password2")
        pwd2.send_keys("reallylonghardpassword")
        pwd2.submit()

        self.assertEqual(
            self.browser.current_url,
            f"{self.live_server_url}{reverse('password_reset_complete')}",
        )


class SNSWebhookTest(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.soft_bounce_asset = load_test_asset("general_soft_bounce.json")
        cls.soft_bounce_msg_large_asset = load_test_asset(
            "msg_large_bounce.json"
        )
        cls.soft_bounce_cnt_rejected_asset = load_test_asset(
            "cnt_rejected_bounce.json"
        )
        cls.hard_bounce_asset = load_test_asset("hard_bounce.json")
        cls.complaint_asset = load_test_asset("complaint.json")
        cls.suppressed_asset = load_test_asset("suppressed_bounce.json")
        cls.no_failed_bounce_asset = load_test_asset("no_bounce.json")

    def send_signal(self, test_asset, event_name, signal) -> None:
        """Function to dispatch signal that mocks a SNS notification event.

        Args:
            test_asset: the json object that contains notification
            event_name: the signal event name
            signal: the signal corresponding to the event
        """
        # Prepare parameters
        message = json.loads(test_asset["Message"])
        mail_obj = message.get("mail")
        event_obj = message.get(event_name, {})

        # Send signal
        signal_kwargs = dict(
            sender=self,
            mail_obj=mail_obj,
            raw_message=test_asset,
        )
        signal_kwargs[f"{event_name}_obj"] = event_obj
        signal.send(**signal_kwargs)

    @mock.patch("cl.users.signals.handle_hard_bounce")
    def test_hard_bounce_signal(self, mock_hard_bounce) -> None:
        """This test checks if handle_hard_bounce function is called when a hard bounce event is received."""
        # Trigger a hard bounce event
        self.send_signal(
            self.hard_bounce_asset, "bounce", signals.bounce_received
        )
        # Check if handle_hard_bounce is called
        mock_hard_bounce.assert_called()

    @mock.patch("cl.users.signals.handle_soft_bounce")
    def test_soft_bounce_signal_failed(self, mock_soft_bounce) -> None:
        """This test checks if handle_soft_bounce function is called when a failed soft bounce event is received."""
        # Trigger a soft bounce event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        # Check if handle_soft_bounce is called
        mock_soft_bounce.assert_called()

    @mock.patch("cl.users.signals.handle_soft_bounce")
    def test_soft_bounce_signal_not_failed(self, mock_soft_bounce) -> None:
        """This test checks if handle_soft_bounce function is not called when a not failed soft bounce event is received."""
        # Trigger a soft bounce event for a no failed action
        self.send_signal(
            self.no_failed_bounce_asset, "bounce", signals.bounce_received
        )
        # Check if handle_soft_bounce is not called
        mock_soft_bounce.assert_not_called()

    @mock.patch("cl.users.signals.handle_complaint")
    def test_complaint_signal(self, mock_complaint) -> None:
        """This test checks if handle_complaint function is called when a complaint event is received."""
        # Trigger a complaint event
        self.send_signal(
            self.complaint_asset, "complaint", signals.complaint_received
        )
        # Check if handle_complaint is called
        mock_complaint.assert_called()

    @mock.patch("cl.users.signals.S3PrivateUUIDStorage")
    @mock.patch("cl.users.signals.logger")
    @mock.patch("cl.users.signals.random.random", return_value=0)
    @override_settings(BOUNCES_STORE_RATE=1)
    def test_store_event_logs_storage_failure(
        self, mock_random, mock_logger, mock_storage
    ) -> None:
        """Storage failures must be visible without failing the webhook."""
        mock_storage.return_value.save.side_effect = RuntimeError("S3 failed")

        user_signals.store_bounce_or_complaint_obj(
            {}, "user@example.com", user_signals.SESEventType.BOUNCE
        )

        mock_logger.exception.assert_called_once()

    @mock.patch("cl.users.email_handlers.logger")
    def test_handle_soft_bounce_unexpected(self, mock_logging) -> None:
        """This test checks if a warning is logged when a unexpected bounceSubType event is received."""
        # Trigger a content_rejected event
        self.send_signal(
            self.soft_bounce_cnt_rejected_asset,
            "bounce",
            signals.bounce_received,
        )
        # Check if warning is logged
        mock_logging.warning.assert_called_with(
            "Unexpected %s soft bounce for %s, message_id: %s",
            "ContentRejected",
            "bounce@simulator.amazonses.com",
            "",
        )

    def test_handle_soft_bounce_create_back_off(self) -> None:
        """This test checks if a back_off event is created for an email address if it doesn't exist previously when a backoff type soft bounce is received."""
        email_backoff_exists = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        ).exists()

        self.assertEqual(email_backoff_exists, False)
        # Trigger a backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        email_backoff_exists = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        ).exists()
        # Check if backoff event was created
        self.assertEqual(email_backoff_exists, True)

    def test_handle_soft_bounce_waiting_back_off(self) -> None:
        """This test checks if a back_off event exists for an email address and is under waiting period, backoff event is not updated."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        email_backoff_exists = email_backoff_event.exists()
        # Check if backoff event was created
        self.assertEqual(email_backoff_exists, True)

        if email_backoff_exists:
            # Store parameters from backoff event
            retry_counter_before = email_backoff_event[0].retry_counter
            next_retry_date_before = email_backoff_event[0].next_retry_date

        # Trigger second backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        email_backoff_event_after = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        # Store parameters after second backoff notification event
        retry_counter_after = email_backoff_event_after[0].retry_counter
        next_retry_date_after = email_backoff_event_after[0].next_retry_date

        # Check parameters were not updated
        self.assertEqual(retry_counter_before, retry_counter_after)
        self.assertEqual(next_retry_date_before, next_retry_date_after)

    def test_handle_soft_bounce_not_waiting_back_off(self) -> None:
        """This test checks if a back_off event exists for an email address and is not under waiting period and, max_retry has not been reached, backoff event is updated."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        # Update next_retry_date to expire waiting time
        EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        ).update(next_retry_date=now() - timedelta(hours=3))

        email_backoff = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        # Store parameters after first backoff event
        retry_counter_before = email_backoff[0].retry_counter
        next_retry_date_before = email_backoff[0].next_retry_date
        # Trigger second backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_after = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        # Store parameters after second backoff notification event
        retry_counter_after = email_backoff_after[0].retry_counter
        next_retry_date_after = email_backoff_after[0].next_retry_date

        # Check parameters were updated
        self.assertNotEqual(retry_counter_before, retry_counter_after)
        self.assertNotEqual(next_retry_date_before, next_retry_date_after)

    def test_handle_soft_bounce_max_retry_reached(self) -> None:
        """This test checks if a back_off event exists for an email address and if is not under waiting period and if max_retry has been reached, email address is banned."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_ban_exist = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        ).exists()
        # Check email address is not banned
        self.assertEqual(email_ban_exist, False)

        # Update next_retry_date to expire waiting time and retry_counter to
        # reach max_retry_counter
        backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        backoff_event.update(
            next_retry_date=now() - timedelta(hours=3), retry_counter=5
        )
        # Trigger second backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_ban_exist = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        ).exists()
        # Check email address is now banned and backoff event deleted
        self.assertEqual(email_ban_exist, True)
        self.assertEqual(backoff_event.count(), 0)

        # Trigger another notification event to check
        # no new ban register is created
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Checks no new ban object is created for this email address
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype,
            EMAIL_NOTIFICATIONS.MAX_RETRY_REACHED,
        )

    def test_handle_soft_bounce_compute_waiting_period(self) -> None:
        """This test checks if the exponential waiting period is computed properly."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        # Update next_retry_date to expire waiting time and retry_counter to 4
        EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        ).update(next_retry_date=now() - timedelta(hours=3), retry_counter=4)

        email_backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        # Store parameter before backoff event is update
        retry_counter_before = email_backoff_event[0].retry_counter
        # Trigger second backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_event_after = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )

        # Store parameters after second backoff event update
        retry_counter_after = email_backoff_event_after[0].retry_counter
        next_retry_date_after = email_backoff_event_after[0].next_retry_date

        # Hours expected for the final backoff waiting period
        expected_waiting_period = 64

        # Obtain waiting period in hours after backoff notification
        waiting_period = next_retry_date_after - now()
        actual_waiting_period = round(waiting_period.total_seconds() / 3600)

        # Check retry counter is updated
        self.assertNotEqual(retry_counter_before, retry_counter_after)
        # Check expected waiting period equals to computed waiting period
        self.assertEqual(expected_waiting_period, actual_waiting_period)

    def test_restart_backoff_event_after_threshold_bounce(self) -> None:
        """This test checks if we properly delete or update a backoff event when a new bounce notification comes in. If the bounce event comes in before BACKOFF_THRESHOLD hours since the last retry, the backoff event is updated. Otherwise, the backoff event is restarted."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        email_backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )

        # Update next_retry_date to simulate the last retry was
        # backoff_threshold hours ago, update retry_counter to 4
        backoff_threshold = settings.BACKOFF_THRESHOLD + 1
        email_backoff_event.update(
            next_retry_date=now() - timedelta(hours=backoff_threshold),
            retry_counter=4,
        )

        # Trigger second backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_event_after = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )

        # Store parameters after second backoff event update
        retry_counter_after = email_backoff_event_after[0].retry_counter
        next_retry_date_after = email_backoff_event_after[0].next_retry_date

        # Backoff event is restarted
        # 2 Hours expected for the next backoff retry
        expected_waiting_period = 2

        # Obtain waiting period in hours after backoff notification
        waiting_period = next_retry_date_after - now()
        actual_waiting_period = round(waiting_period.total_seconds() / 3600)

        # Check retry counter is updated
        self.assertEqual(retry_counter_after, 0)
        # Check expected waiting period equals to computed waiting period
        self.assertEqual(expected_waiting_period, actual_waiting_period)

    @mock.patch("cl.users.email_handlers.logger")
    def test_handle_hard_bounce_unexpected(self, mock_logging) -> None:
        """This test checks if a warning is logged and email address is banned when an unexpected hard bounceSubType event is received. Also checks that if an email address is previously banned avoid creating a new ban object for that email address."""
        # Trigger a suppressed_asset event
        self.send_signal(
            self.suppressed_asset,
            "bounce",
            signals.bounce_received,
        )
        # Check if a warning is logged
        mock_logging.warning.assert_called_with(
            "Unexpected %s hard bounce for %s",
            "Suppressed",
            "bounce@simulator.amazonses.com",
        )
        email_ban_count = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        ).count()

        # Check if email address is now banned
        self.assertEqual(email_ban_count, 1)

        # Trigger another suppressed_asset event
        self.send_signal(
            self.suppressed_asset,
            "bounce",
            signals.bounce_received,
        )

        email_ban_count = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        ).count()

        # Check no additional email ban object is created
        self.assertEqual(email_ban_count, 1)

    def test_handle_hard_bounce(self) -> None:
        """This test checks if an email address is banned when a hard bounce event is received. Also checks that if an email address is previously banned avoid to create a new ban register for that email address."""
        # Trigger a hard_bounce event
        self.send_signal(
            self.hard_bounce_asset,
            "bounce",
            signals.bounce_received,
        )

        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Checks email address is now banned
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.GENERAL
        )

        # Trigger another hard_bounce event
        self.send_signal(
            self.suppressed_asset,
            "bounce",
            signals.bounce_received,
        )

        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Check no additional email ban object is created
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.GENERAL
        )

    def test_handle_complaint(self) -> None:
        """This test checks if an email address is banned when a complaint event is received. Also checks that if an email address is previously banned avoid to create a new ban register for that email address."""
        # Trigger a complaint event
        self.send_signal(
            self.complaint_asset, "complaint", signals.complaint_received
        )

        email_ban = EmailFlag.objects.filter(
            email_address="complaint@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Checks email address is now banned
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.COMPLAINT
        )

        # Trigger another complaint event
        self.send_signal(
            self.complaint_asset, "complaint", signals.complaint_received
        )

        email_ban = EmailFlag.objects.filter(
            email_address="complaint@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Check no additional email ban object is created
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.COMPLAINT
        )

    @mock.patch(
        "cl.users.management.commands.cl_retry_failed_email.schedule_failed_email"
    )
    def test_check_recipient_deliverability(self, mock_schedule) -> None:
        """This test checks if schedule_failed_email function is called if recipient's deliverability is proven."""
        # Trigger soft bounce event to create backoff event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        email_backoff_exists = email_backoff_event.exists()
        # Check if backoff event was created
        self.assertEqual(email_backoff_exists, True)

        # Fake time, DELIVERABILITY_THRESHOLD hours after backoff event expires
        first_retry_future_time = 2 + settings.DELIVERABILITY_THRESHOLD
        fake_now_1 = now() + timedelta(hours=first_retry_future_time)
        with time_machine.travel(fake_now_1, tick=False):
            # Check recipient's deliverability 3 hours in the future
            # One hour after backoff event expires
            handle_failing_emails()

        # Check if schedule_failed_email is called
        mock_schedule.assert_called()
        # Backoff event checked field is set to True
        self.assertEqual(email_backoff_event[0].checked, fake_now_1)

        # Trigger a new soft bounce event to update the backoff event
        with time_machine.travel(fake_now_1, tick=False):
            self.send_signal(
                self.soft_bounce_asset, "bounce", signals.bounce_received
            )

        # Backoff event is updated, checked set to False.
        self.assertEqual(email_backoff_event[0].checked, None)
        self.assertEqual(email_backoff_event.count(), 1)
        self.assertEqual(email_backoff_event[0].retry_counter, 1)

        # Fake time DELIVERABILITY_THRESHOLD hours after backoff event expires
        second_retry_future_time = 4 + settings.DELIVERABILITY_THRESHOLD
        fake_now_2 = fake_now_1 + timedelta(hours=second_retry_future_time)
        with time_machine.travel(fake_now_2, tick=False):
            # Check recipient's deliverability
            handle_failing_emails()

        # Check if schedule_failed_email is called and backoff marked checked
        self.assertEqual(mock_schedule.call_count, 2)
        self.assertEqual(email_backoff_event[0].checked, fake_now_2)

    @mock.patch(
        "cl.users.management.commands.cl_retry_failed_email.schedule_failed_email"
    )
    def test_check_recipient_deliverability_fails(self, mock_schedule) -> None:
        """This test checks if the backoff event it's not deleted and schedule_failed_email function is not called if recipient's deliverability is not proven."""
        # Trigger soft bounce event to create backoff event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        email_backoff_exists = email_backoff_event.exists()
        # Check if backoff event was created
        self.assertEqual(email_backoff_exists, True)

        # Fake time DELIVERABILITY_THRESHOLD hours after backoff event expires
        first_retry_future_time = 2 + settings.DELIVERABILITY_THRESHOLD
        fake_now_1 = now() + timedelta(hours=first_retry_future_time)
        with time_machine.travel(fake_now_1, tick=False):
            # Trigger soft bounce event to update the backoff event
            self.send_signal(
                self.soft_bounce_asset, "bounce", signals.bounce_received
            )
        self.assertEqual(email_backoff_event[0].checked, None)

        # Fake time one hour before backoff event expires.
        second_retry_future_time = 3 + settings.DELIVERABILITY_THRESHOLD
        fake_now_2 = fake_now_1 + timedelta(hours=second_retry_future_time)
        with time_machine.travel(fake_now_2, tick=False):
            # Check recipient's deliverability, deliverability shouldn't be
            # proven.
            handle_failing_emails()

        email_backoff_exists = email_backoff_event.exists()
        # Check if backoff event was not deleted
        self.assertEqual(email_backoff_exists, True)

        # Check if schedule_failed_email is not called
        mock_schedule.assert_not_called()
        # Backoff event checked continue as False
        self.assertEqual(email_backoff_event[0].checked, None)

    def test_update_ban_object(self) -> None:
        """This test checks if an email ban object is updated when receiving a new ban notification, e.g: complaint -> hard bounce."""
        # Trigger a complaint event
        self.send_signal(
            self.complaint_asset, "complaint", signals.complaint_received
        )

        email_ban = EmailFlag.objects.filter(
            email_address="complaint@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Checks email address is now banned due to a complaint
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.COMPLAINT
        )

        # Trigger a hard_bounce event
        self.send_signal(
            self.hard_bounce_asset,
            "bounce",
            signals.bounce_received,
        )

        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Checks email ban is updated with the hard bounce subtype
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.GENERAL
        )


@override_settings(
    EMAIL_BACKEND="cl.lib.email_backends.EmailBackend",
    BASE_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_BCC_COPY_RATE=0,
)
class CustomBackendEmailTest(RestartSentEmailQuotaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserFactory()
        cls.hard_bounce_asset = load_test_asset("hard_bounce.json")
        cls.soft_bounce_asset = load_test_asset("general_soft_bounce.json")
        cls.soft_bounce_asset_2 = load_test_asset("general_soft_bounce_2.json")
        cls.soft_bounce_msg_large_asset = load_test_asset(
            "msg_large_bounce.json"
        )
        cls.complaint_asset = load_test_asset("complaint.json")

        cls.attachment_150 = TEST_ASSETS_DIR / "file_sample_150kB.pdf"
        cls.attachment_500 = TEST_ASSETS_DIR / "file_example_500kB.pdf"
        cls.restart_sent_email_quota()

    def send_signal(self, test_asset, event_name, signal) -> None:
        """Function to dispatch signal that mocks a SNS notification event.

        Args:
            test_asset: the json object that contains notification
            event_name: the signal event name
            signal: the signal corresponding to the event
        """
        # Prepare parameters
        message = json.loads(test_asset["Message"])
        mail_obj = message.get("mail")
        event_obj = message.get(event_name, {})

        # Send signal
        signal_kwargs = dict(
            sender=self,
            mail_obj=mail_obj,
            raw_message=test_asset,
        )
        signal_kwargs[f"{event_name}_obj"] = event_obj
        signal.send(**signal_kwargs)

    def test_send_mail_function(self) -> None:
        """This test checks if Django send_mail() works properly using the custom email backend, the email should be stored automatically."""
        send_mail(
            subject="This is the subject",
            message="Body goes here",
            html_message="<p>Body goes here</p>",
            from_email="testing@courtlistener.com",
            recipient_list=["success@simulator.amazonses.com"],
        )

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(
            stored_email[0].to, ["success@simulator.amazonses.com"]
        )
        self.assertEqual(stored_email[0].plain_text, "Body goes here\n")
        self.assertEqual(
            stored_email[0].html_message, "<p>Body goes here</p>\n"
        )

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        message_sent = mail.outbox[0]
        message = message_sent.message()

        # Extract body content from the message
        plaintext_body, html_body = get_email_body(message)

        # Verify if the email unique identifier "X-CL-ID" header was added
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        # Compare body contents
        self.assertEqual(plaintext_body, "Body goes here\n")
        self.assertEqual(html_body, "<p>Body goes here</p>\n")

    @patch("boto3.Session")
    def test_email_as_bytes_ses_compatibility(
        self, mock_session: MagicMock
    ) -> None:
        """Verify django-ses email sending works with Python 3.13.

        This is a regression test for issue #6736 where Python 3.13 removed
        the `linesep` parameter from Message.as_bytes(), causing a TypeError
        when sending emails via django-ses. The fix was to upgrade django-ses
        to a version with Python 3.13 support (4.6.0+).

        This test uses the actual SESBackend with a mocked boto3 session to
        exercise the code path that calls message.as_bytes().
        """
        # Mock the boto3 session and SES client
        mock_client = MagicMock()
        mock_client.send_raw_email.return_value = {
            "MessageId": "test-id",
            "ResponseMetadata": {"RequestId": "test-request-id"},
        }
        mock_session.return_value.client.return_value = mock_client

        email = EmailMultiAlternatives(
            subject="Test as_bytes compatibility",
            body="Plain text body",
            from_email="testing@courtlistener.com",
            to=["success@simulator.amazonses.com"],
        )
        email.attach_alternative("<p>HTML body</p>", "text/html")

        # Send through the actual SES backend - this exercises the code path
        # that calls message.as_bytes() internally. Before django-ses 4.6.0,
        # this would raise: TypeError: Message.as_bytes() got an unexpected
        # keyword argument 'linesep'
        backend = SESBackend()
        backend.send_messages([email])

        # Verify the mocked SES client was called
        mock_client.send_raw_email.assert_called_once()

    def test_email_message_class(self) -> None:
        """This test checks if Django EmailMessage class works properly using the custom email backend, the email should be stored automatically."""
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["success@simulator.amazonses.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
            reply_to=["reply_success@simulator.amazonses.com"],
        )

        email.send()

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(
            stored_email[0].to, ["success@simulator.amazonses.com"]
        )
        self.assertEqual(stored_email[0].plain_text, "Body goes here\n")
        self.assertEqual(
            stored_email[0].bcc, ["bcc_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            stored_email[0].cc, ["cc_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            stored_email[0].reply_to, ["reply_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            stored_email[0].headers, {"X-Entity-Ref-ID": "9598e6b0-d88c-488e"}
        )

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        message_sent = mail.outbox[0]
        message = message_sent.message()

        # Extract body content from the message
        plaintext_body, html_body = get_email_body(message)

        # Verify if the email unique identifier "X-CL-ID" header was added
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        # Compare body contents, this message only has plain/text version
        self.assertEqual(plaintext_body, "Body goes here\n")
        self.assertEqual(html_body, "")

    def test_multialternative_email(self) -> None:
        """This test checks if Django EmailMultiAlternatives class works properly sending html and plain versions using the custom backend email,the email should be stored automatically."""
        msg = EmailMultiAlternatives(
            subject="This is the subject",
            body="Body goes here 世界 ñ ⚖️",
            from_email="testing@courtlistener.com",
            to=["success@simulator.amazonses.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        html = "<p>Body goes here 世界 ñ ⚖️</p>"
        msg.attach_alternative(html, "text/html")
        msg.send()

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(
            stored_email[0].to, ["success@simulator.amazonses.com"]
        )
        self.assertEqual(
            stored_email[0].plain_text, "Body goes here 世界 ñ ⚖️\n"
        )
        self.assertEqual(
            stored_email[0].html_message, "<p>Body goes here 世界 ñ ⚖️</p>\n"
        )
        self.assertEqual(
            stored_email[0].bcc, ["bcc_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            stored_email[0].cc, ["cc_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            stored_email[0].headers, {"X-Entity-Ref-ID": "9598e6b0-d88c-488e"}
        )

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        message_sent = mail.outbox[0]
        message = message_sent.message()

        # Extract body content from the message
        plaintext_body, html_body = get_email_body(message)

        # Verify if the email unique identifier "X-CL-ID" header was added
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        # Compare body contents, this message has a plain and html version
        self.assertEqual(plaintext_body, "Body goes here 世界 ñ ⚖️\n")
        self.assertEqual(html_body, "<p>Body goes here 世界 ñ ⚖️</p>\n")

    def test_multialternative_only_plain_email(self) -> None:
        """This test checks if Django EmailMultiAlternatives class works properly sending plain version using the custom backend email,the email should be stored automatically."""
        msg = EmailMultiAlternatives(
            subject="This is the subject",
            body="Body goes here",
            from_email="testing@courtlistener.com",
            to=["success@simulator.amazonses.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        msg.send()

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(stored_email[0].plain_text, "Body goes here\n")
        self.assertEqual(stored_email[0].html_message, "")

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        message_sent = mail.outbox[0]
        message = message_sent.message()

        # Extract body content from the message
        plaintext_body, html_body = get_email_body(message)

        # Verify if the email unique identifier "X-CL-ID" header was added
        # and original headers are preserved
        self.assertTrue(message_sent.extra_headers["X-Entity-Ref-ID"])
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        # Compare body contents, this message has only plain/text version
        self.assertEqual(plaintext_body, "Body goes here\n")
        self.assertEqual(html_body, "")

    def test_multialternative_only_html_email(self) -> None:
        """This test checks if Django EmailMultiAlternatives class works properly sending html version using the custom backend email,the email should be stored automatically."""
        msg = EmailMultiAlternatives(
            subject="This is the subject",
            body="<p>Body goes here</p>",
            from_email="testing@courtlistener.com",
            to=["success@simulator.amazonses.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        msg.content_subtype = "html"
        msg.send()

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.latest("id")
        self.assertEqual(stored_email.html_message, "<p>Body goes here</p>\n")
        self.assertEqual(stored_email.plain_text, "")

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        message_sent = mail.outbox[0]
        message = message_sent.message()
        # Extract body content from the message
        plaintext_body, html_body = get_email_body(message)

        # Verify if the email unique identifier "X-CL-ID" header was added
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        # Compare body contents, this message has only html/text version
        self.assertEqual(plaintext_body, "")
        self.assertEqual(html_body, "<p>Body goes here</p>\n")

    def test_sending_email_with_attachment(self) -> None:
        """This test checks if Django EmailMessage class works properly sending a message with an attachment using the custom email backend."""
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["success@simulator.amazonses.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )

        email.attach_file(self.attachment_150)
        email.send()

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)
        message_sent = mail.outbox[0]

        # Confirm the attachment is sent
        self.assertEqual(len(message_sent.attachments), 1)

    def test_link_user_to_email(self) -> None:
        """This test checks if a User is properly linked to a stored Email is created, we search for the user by email address if found it's assigned."""
        # Get user factory
        user_email = self.user

        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            [user_email.email],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        email.send()

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(stored_email[0].user_id, user_email.id)

    def test_sending_to_banned_email(self) -> None:
        """This test checks if an email address is banned and we try to send it an email, the message is discarded and not stored."""
        # Trigger a hard_bounce event
        self.send_signal(
            self.hard_bounce_asset,
            "bounce",
            signals.bounce_received,
        )

        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )

        # Checks email address is now banned
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.GENERAL
        )

        send_mail(
            "Subject here",
            "Here is the message.",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
            fail_silently=False,
        )

        # Confirm if email is not sent
        self.assertEqual(len(mail.outbox), 0)

        # Confirm if email is not stored
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 0)

    def test_sending_email_within_back_off(self) -> None:
        """This test checks if an email address is under a backoff waiting period and we try to send it an email, the message is stored but not sent."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        email_backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        email_backoff_exists = email_backoff_event.exists()
        # Check if backoff event was created
        self.assertEqual(email_backoff_exists, True)

        send_mail(
            "Subject here",
            "Here is the message.",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
            fail_silently=False,
        )

        # Confirm if email is stored
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)

        # Confirm if email is not sent
        self.assertEqual(len(mail.outbox), 0)

    def test_compose_message_from_db(self) -> None:
        """This test checks if we can compose and send a new message based on a stored message."""
        msg = EmailMultiAlternatives(
            subject="This is the subject",
            body="Body goes here",
            from_email="testing@courtlistener.com",
            to=["success@simulator.amazonses.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            reply_to=["reply_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        html = "<p>Body goes here</p>"
        msg.attach_alternative(html, "text/html")
        msg.send()

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        # Retrieve the stored message by message_id
        first_stored_email = EmailSent.objects.filter()[0]
        message_id = first_stored_email.message_id
        stored_email = EmailSent.objects.get(message_id=message_id)

        # Compose and send the email based on the stored message
        email = EmailMultiAlternatives(
            stored_email.subject,
            stored_email.plain_text,
            stored_email.from_email,
            stored_email.to,
            bcc=stored_email.bcc,
            cc=stored_email.cc,
            reply_to=stored_email.reply_to,
            headers=stored_email.headers,
        )
        html = stored_email.html_message
        email.attach_alternative(html, "text/html")
        email.send()

        # Confirm if we have two stored messages
        stored_email = EmailSent.objects.filter()
        self.assertEqual(stored_email.count(), 2)

        # Confirm if second email is sent
        self.assertEqual(len(mail.outbox), 2)

        message_sent = mail.outbox[1]
        message = message_sent.message()

        plaintext_body, html_body = get_email_body(message)
        # Compare second message sent with the original message content
        self.assertEqual(message_sent.subject, "This is the subject")
        self.assertEqual(plaintext_body, "Body goes here\n")
        self.assertEqual(html_body, "<p>Body goes here</p>\n")
        self.assertEqual(message_sent.from_email, "testing@courtlistener.com")
        self.assertEqual(message_sent.to, ["success@simulator.amazonses.com"])
        self.assertEqual(
            message_sent.bcc, ["bcc_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            message_sent.cc, ["cc_success@simulator.amazonses.com"]
        )
        self.assertEqual(
            message_sent.reply_to, ["reply_success@simulator.amazonses.com"]
        )
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        self.assertTrue(message_sent.extra_headers["X-Entity-Ref-ID"])

    def test_normalize_addresses(self) -> None:
        """Test if the normalize_addresses function parses and normalizes properly different combinations of list recipients, returns a list of normalized email addresses."""
        test_cases = (
            (
                [
                    "success@simulator.amazonses.com",
                    "bounce@simulator.amazonses.com",
                    "complaint@simulator.amazonses.com",
                ],
                [
                    "success@simulator.amazonses.com",
                    "bounce@simulator.amazonses.com",
                    "complaint@simulator.amazonses.com",
                ],
            ),
            (
                [
                    "Admin User <success_1@simulator.amazonses.com>",
                    "New User <bounce_1@simulator.amazonses.com>",
                    "complaint_1@simulator.amazonses.com",
                ],
                [
                    "success_1@simulator.amazonses.com",
                    "bounce_1@simulator.amazonses.com",
                    "complaint_1@simulator.amazonses.com",
                ],
            ),
            (
                [
                    "<success_2@simulator.amazonses.com>",
                    "<bounce_2@simulator.amazonses.com>",
                    "complaint_2@simulator.amazonses.com",
                ],
                [
                    "success_2@simulator.amazonses.com",
                    "bounce_2@simulator.amazonses.com",
                    "complaint_2@simulator.amazonses.com",
                ],
            ),
            (
                ["success@simulator.amazonses.com"],
                ["success@simulator.amazonses.com"],
            ),
            ([], []),
        )

        for test, result in test_cases:
            normalized_emails = normalize_addresses(test)
            self.assertEqual(normalized_emails, result)

    def test_sending_multiple_recipients_email(self) -> None:
        """Test if we can send a message to multiple recipients, bcc, cc, and reply_to email addresses.

        We should store recipients, bcc, cc, and reply_to as a list of
        normalized email addresses.
        """
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "User Admin <testing@courtlistener.com>",
            [
                "Admin User <success@simulator.amazonses.com>",
                "bounce@simulator.amazonses.com",
                "<complaint@simulator.amazonses.com>",
            ],
            bcc=["BCC User <bcc@example.com>", "bcc@example.com"],
            cc=["CC User <cc@example.com>", "cc@example.com"],
            reply_to=["Reply User <another@example.com>", "reply@example.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        email.send()

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)
        message_sent = mail.outbox[0]

        self.assertEqual(
            message_sent.from_email, "User Admin <testing@courtlistener.com>"
        )
        self.assertEqual(
            message_sent.to,
            [
                "success@simulator.amazonses.com",
                "bounce@simulator.amazonses.com",
                "complaint@simulator.amazonses.com",
            ],
        )
        self.assertEqual(
            message_sent.bcc, ["BCC User <bcc@example.com>", "bcc@example.com"]
        )
        self.assertEqual(
            message_sent.cc, ["CC User <cc@example.com>", "cc@example.com"]
        )
        self.assertEqual(
            message_sent.reply_to,
            ["Reply User <another@example.com>", "reply@example.com"],
        )

        message = message_sent.message()
        # Extract body content from the message
        plaintext_body, html_body = get_email_body(message)

        # Confirm if normal email version is sent
        self.assertEqual(plaintext_body, "Body goes here\n")

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(stored_email[0].plain_text, "Body goes here\n")
        self.assertEqual(
            stored_email[0].from_email,
            "User Admin <testing@courtlistener.com>",
        )
        self.assertEqual(
            stored_email[0].to,
            [
                "success@simulator.amazonses.com",
                "bounce@simulator.amazonses.com",
                "complaint@simulator.amazonses.com",
            ],
        )
        self.assertEqual(
            stored_email[0].bcc, ["bcc@example.com", "bcc@example.com"]
        )
        self.assertEqual(
            stored_email[0].cc, ["cc@example.com", "cc@example.com"]
        )
        self.assertEqual(
            stored_email[0].reply_to,
            ["another@example.com", "reply@example.com"],
        )

    def test_sending_multiple_recipients_banned_email(self) -> None:
        """When sending an email to multiple recipients we verify if each recipient is not banned, we remove the banned email addresses from the list of recipients to avoid sending email to those addresses."""
        # Trigger a hard_bounce event
        self.send_signal(
            self.hard_bounce_asset,
            "bounce",
            signals.bounce_received,
        )
        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )
        # Checks email address is now banned
        self.assertEqual(email_ban.count(), 1)
        self.assertEqual(
            email_ban[0].notification_subtype, EMAIL_NOTIFICATIONS.GENERAL
        )

        send_mail(
            "Subject here",
            "Here is the message.",
            "testing@courtlistener.com",
            [
                "success@simulator.amazonses.com",
                "bounce@simulator.amazonses.com",
                "complaint@simulator.amazonses.com",
            ],
            fail_silently=False,
        )

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        # Send only to no banned email addresses
        message_sent = mail.outbox[0]
        self.assertEqual(
            message_sent.to,
            [
                "success@simulator.amazonses.com",
                "complaint@simulator.amazonses.com",
            ],
        )

        # Confirm if email is stored
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)

    def test_sending_multiple_recipients_all_banned(self) -> None:
        """When sending an email to multiple recipients and all of them are banned, we discard the message, we don't send and store it."""
        # Trigger a hard_bounce event
        self.send_signal(
            self.hard_bounce_asset,
            "bounce",
            signals.bounce_received,
        )
        # Trigger a complaint event
        self.send_signal(
            self.complaint_asset, "complaint", signals.complaint_received
        )
        send_mail(
            "Subject here",
            "Here is the message.",
            "testing@courtlistener.com",
            [
                "bounce@simulator.amazonses.com",
                "complaint@simulator.amazonses.com",
            ],
            fail_silently=False,
        )

        # Confirm if email is not sent
        self.assertEqual(len(mail.outbox), 0)
        # Confirm if email is not stored
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 0)

    def test_sending_multiple_recipients_within_backoff(self) -> None:
        """When sending an email to multiple recipients, if we detect an email address that is under a backoff waiting period we should eliminate that address from the recipient list to avoid sending to it and queue for sending later."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        send_mail(
            "Subject here",
            "Here is the message.",
            "testing@courtlistener.com",
            [
                "success_back@simulator.amazonses.com",
                "bounce@simulator.amazonses.com",
                "complaint_back@simulator.amazonses.com",
            ],
            fail_silently=False,
        )

        # Confirm if email is sent
        self.assertEqual(len(mail.outbox), 1)

        # Send only to addresses that are not under a backoff waiting period
        message_sent = mail.outbox[0]
        self.assertEqual(
            message_sent.to,
            [
                "success_back@simulator.amazonses.com",
                "complaint_back@simulator.amazonses.com",
            ],
        )

        # Confirm if email is stored
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)

    def test_sending_multiple_recipients_all_within_backoff(self) -> None:
        """When sending an email to multiple recipients, if we detect that all email addresses are under a backoff waiting period we don't send the message, we should store the message."""
        # Trigger first backoff notification event
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )
        # Trigger second backoff notification event
        self.send_signal(
            self.soft_bounce_asset_2, "bounce", signals.bounce_received
        )
        msg_count = send_mail(
            "Subject here",
            "Here is the message.",
            "testing@courtlistener.com",
            [
                "bounce@simulator.amazonses.com",
                "soft_bounce@simulator.amazonses.com",
            ],
        )
        # Confirm if email is not sent
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(msg_count, 0)

        # Confirm if email is stored
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)

    def call_bcc_random(self, message, bcc_rate, iterations) -> int:
        """This function simulates n (iterations) calls to the add_bcc_random function and returns a counter_bcc that represents the number of messages that are bcc'ed."""
        counter_bcc = 0
        for i in range(iterations):
            message = add_bcc_random(message, bcc_rate)
            if message.bcc:
                counter_bcc += 1
            # Clean bcc to test next iteration.
            message.bcc = []
        return counter_bcc

    def average_bcc_random(self, message, bcc_rate, iterations) -> int:
        """This function simulates 50 calls to the call_bcc_random function and returns the average number of times that add_bcc_random returned True."""
        total = 0
        for _ in range(50):
            val = self.call_bcc_random(message, bcc_rate, iterations)
            total = total + val
        average = total / 50
        return int(round(average))

    def test_add_bcc_random(self) -> None:
        """Test the add_bcc_random function to verify if it produces the expected results based on the bcc_rate provided.

        We use call_bcc_random(bcc_rate, iterations) function with a bcc_rate
        to simulate n calls of the add_bcc_random function, this functions
        returns the total number of times that add_bcc_random returned True
        """
        # Test different BCC rates
        # No messages are BCC'ed
        zero_bcc_rate = 0
        # All messages are BCC'ed
        all_bcc_rate = 1
        # 10% are BCC'ed
        ten_bcc_rate = 0.1
        # 1% are BCC'ed
        one_bcc_rate = 0.01

        message = EmailMessage(
            "This is the subject",
            "Body goes here",
            "User Admin <testing@courtlistener.com>",
            [
                "bounce@simulator.amazonses.com",
            ],
        )

        # Get the average number of times that add_bcc_random returns True
        # for different bcc_rate and 10_000 iterations
        average_ten = self.average_bcc_random(message, ten_bcc_rate, 10_000)
        average_one = self.average_bcc_random(message, one_bcc_rate, 10_000)
        average_none = self.average_bcc_random(message, zero_bcc_rate, 10_000)
        average_all = self.average_bcc_random(message, all_bcc_rate, 10_000)

        # For 0.1 bcc rate of 10_000 calls we should get a number very close
        # to 1000, however, to ensure the test never fails we use a range
        # between 900 and 1100
        self.assertTrue(average_ten >= 900 and average_ten <= 1100)

        # For 0.01 bcc rate of 10_000 calls we should get a number very close
        # to 100, however, to ensure the test never fails we use a range
        # between 90 and 110
        self.assertTrue(average_one >= 90 and average_one <= 110)

        # For 1 bcc rate of 10_000 calls we should get 10_000
        self.assertEqual(average_all, 10_000)

        # For 0 bcc rate of 10_000 calls we should get 0
        self.assertEqual(average_none, 0)

    @override_settings(EMAIL_BCC_COPY_RATE=1)
    def test_add_bcc_to_emails(self) -> None:
        """This test checks if bcc is added to the message when we use a EMAIL_BCC_COPY_RATE = 1, all messages should be bcc'ed."""
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "User Admin <testing@courtlistener.com>",
            [
                "Admin User <success@simulator.amazonses.com>",
            ],
        )

        email.send()
        # Verify if BCC was added to the message
        message_sent = mail.outbox[0]
        self.assertEqual(message_sent.bcc, [settings.BCC_EMAIL_ADDRESS])
        # Retrieve stored email and compare content, additional BCC shouldn't
        # be stored because is not part of the original message
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email[0].bcc, [])

        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "User Admin <testing@courtlistener.com>",
            [
                "Admin User <success@simulator.amazonses.com>",
            ],
            bcc=("BCC User <bcc@example.com>", "bcc@example.com"),
        )
        email.send()
        message_sent = mail.outbox[1]
        # Verify if BCC was added to the message as an additional address
        self.assertEqual(
            message_sent.bcc,
            [
                "BCC User <bcc@example.com>",
                "bcc@example.com",
                settings.BCC_EMAIL_ADDRESS,
            ],
        )
        # Retrieve stored email and compare content, additional BCC shouldn't
        # be stored because is not part of the original message
        stored_email = EmailSent.objects.all()
        self.assertEqual(
            stored_email[1].bcc, ["bcc@example.com", "bcc@example.com"]
        )

    @override_settings(EMAIL_BCC_COPY_RATE=0)
    def test_avoid_add_bcc_to_emails(self) -> None:
        """This test checks if bcc is not added to the message when we use a EMAIL_BCC_COPY_RATE = 0, no messages should be bcc'ed."""
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "User Admin <testing@courtlistener.com>",
            [
                "Admin User <success@simulator.amazonses.com>",
            ],
        )

        email.send()
        # Verify if the BCC was not added to the message
        message_sent = mail.outbox[0]
        self.assertEqual(message_sent.bcc, [])
        # Retrieve stored email and compare content, additional BCC shouldn't
        # be stored because is not part of the original message
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email[0].bcc, [])

        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "User Admin <testing@courtlistener.com>",
            [
                "Admin User <success@simulator.amazonses.com>",
            ],
            bcc=("BCC User <bcc@example.com>", "bcc@example.com"),
        )
        email.send()
        message_sent = mail.outbox[1]
        # Verify if the BCC was not added to the message
        self.assertEqual(
            message_sent.bcc, ["BCC User <bcc@example.com>", "bcc@example.com"]
        )
        # Retrieve stored email and compare content, additional BCC shouldn't
        # be stored because is not part of the original message
        stored_email = EmailSent.objects.all()
        self.assertEqual(
            stored_email[1].bcc, ["bcc@example.com", "bcc@example.com"]
        )

    @patch(
        "cl.lib.email_backends.get_email_prefix",
        return_value="test-email-counter",
    )
    @override_settings(EMAIL_MAX_TEMP_COUNTER=5)
    def test_redis_email_counter(self, mock_prefix) -> None:
        """Test logic to count the number of emails sent by the app."""
        self.restart_sent_email_quota("test-email-counter")
        for i in range(23):
            email = EmailMessage(
                f"This is the subject {i}",
                "Body goes here",
                "testing@courtlistener.com",
                ["bounce@simulator.amazonses.com"],
            )
            email.send()

        r = get_redis_interface("CACHE")
        self.assertEqual(int(r.get("test-email-counter:temp_counter")), 3)
        self.assertEqual(r.zcard("test-email-counter:delivery_attempts"), 4)
        email_counter = get_email_count(r)
        self.assertEqual(email_counter, 23)

    @patch(
        "cl.lib.email_backends.get_email_prefix",
        return_value="test-emergency-break",
    )
    @override_settings(
        EMAIL_EMERGENCY_THRESHOLD=5,
    )
    def test_daily_quota_emergency_brake(self, mock_prefix) -> None:
        """Test email daily quota emergency brake."""
        self.restart_sent_email_quota("test-emergency-break")
        # Send 5 emails independently.
        for i in range(5):
            email = EmailMessage(
                f"This is the subject {i}",
                "Body goes here",
                "testing@courtlistener.com",
                ["bounce@simulator.amazonses.com"],
            )
            email.send()

        # Confirm emails went out and were stored.
        self.assertEqual(len(mail.outbox), 5)
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 5)

        r = get_redis_interface("CACHE")
        email_counter = get_email_count(r)
        self.assertEqual(email_counter, 5)

        # Send an additional email that exceeds the quota.
        email = EmailMessage(
            "This is the subject 6",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        # The Emergency brake error should be triggered.
        with self.assertRaisesMessage(ValueError, "Emergency brake engaged"):
            email.send()
        # No additional message should be stored.
        self.assertEqual(stored_email.count(), 5)

    @patch(
        "cl.lib.email_backends.get_email_prefix",
        return_value="test-mass-email",
    )
    @override_settings(
        EMAIL_EMERGENCY_THRESHOLD=5,
    )
    def test_daily_quota_emergency_brake_mass_mail(self, mock_prefix) -> None:
        """Test email daily quota emergency brake sending mass email."""
        self.restart_sent_email_quota("test-mass-email")
        # Send 5 emails at once.
        messages = []
        for i in range(5):
            email = EmailMessage(
                f"This is the subject {i}",
                "Body goes here",
                "testing@courtlistener.com",
                ["bounce@simulator.amazonses.com"],
            )
            messages.append(email)
        connection = get_connection()
        connection.send_messages(messages)

        # Confirm emails went out and were stored.
        self.assertEqual(len(mail.outbox), 5)
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 5)
        r = get_redis_interface("CACHE")
        email_counter = get_email_count(r)
        self.assertEqual(email_counter, 5)

        # Send an additional email that exceeds the quota.
        email = EmailMessage(
            "This is the subject 6",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        # The Emergency brake error should be triggered.
        with self.assertRaisesMessage(
            ValueError,
            "Emergency brake engaged to prevent email quota exhaustion",
        ):
            email.send()
        # No additional message should be stored.
        self.assertEqual(stored_email.count(), 5)


class DeleteOldEmailsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.msg1 = EmailSentFactory()
        cls.msg2 = EmailSentFactory()
        cls.msg3 = EmailSentFactory()
        # Update date_created to simulate two emails are older than 15 days
        cls.msg1.date_created = now() - timedelta(days=16)
        cls.msg1.save()
        cls.msg2.date_created = now() - timedelta(days=16)
        cls.msg2.save()

    def test_delete_old_emails(self):
        """This test checks if delete_old_emails function works properly it should delete only emails older than the specified number of days."""
        stored_email = EmailSent.objects.all()
        # Before deleting emails there should be 3 stored emails
        self.assertEqual(stored_email.count(), 3)

        # Delete emails older than 15 days.
        older_than_days = 15
        deleted = delete_old_emails(older_than_days)
        self.assertEqual(deleted, 2)

        # After deleting there should be 1 stored email
        self.assertEqual(stored_email.count(), 1)


@override_settings(
    EMAIL_BACKEND="cl.lib.email_backends.EmailBackend",
    BASE_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_BCC_COPY_RATE=0,
)
class RetryFailedEmailTest(RestartSentEmailQuotaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserFactory()
        cls.soft_bounce_asset = load_test_asset("general_soft_bounce.json")
        cls.soft_bounce_with_id_asset = load_test_asset(
            "soft_bounce_msg_id.json"
        )
        cls.restart_sent_email_quota()

    def send_signal(self, test_asset, event_name, signal) -> None:
        """Function to dispatch signal that mocks a SNS notification event.

        Args:
            test_asset: the json object that contains notification
            event_name: the signal event name
            signal: the signal corresponding to the event
        """
        # Prepare parameters
        message = json.loads(test_asset["Message"])
        mail_obj = message.get("mail")
        event_obj = message.get(event_name, {})

        # Send signal
        signal_kwargs = dict(
            sender=self,
            mail_obj=mail_obj,
            raw_message=test_asset,
        )
        signal_kwargs[f"{event_name}_obj"] = event_obj
        signal.send(**signal_kwargs)

    @mock.patch("cl.users.email_handlers.logger")
    def test_avoid_enqueue_a_non_existing_message(self, mock_logging) -> None:
        """This test checks if a warning is logged when trying to enqueue a message but the stored message doesn't exist anymore because it was deleted."""
        # Create a backoff event message ID:
        # 5e9b3e8e-93c8-497f-abd4-00f6ddd566f0
        self.send_signal(
            self.soft_bounce_with_id_asset, "bounce", signals.bounce_received
        )
        # Check message is not queued
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 0)

        # Check if warning is logged
        mock_logging.warning.assert_called_with(
            "The message: %s can't be enqueued because it doesn't exist anymore.",
            "5e9b3e8e-93c8-497f-abd4-00f6ddd566f0",
        )

    def test_compose_message_from_db_retrieve_user_email(self) -> None:
        """This test checks if we can compose an email object from the stored message, and also verify if we can retrieve the updated user email address in case it has changed."""
        # Get user factory
        user_email = self.user

        # Send a message to user_email
        msg = EmailMultiAlternatives(
            subject="This is the subject",
            body="Body goes here",
            from_email="testing@courtlistener.com",
            to=[user_email.email],
            bcc=["bcc_success@simulator.amazonses.com"],
            cc=["cc_success@simulator.amazonses.com"],
            reply_to=["reply_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        html = "<p>Body goes here</p>"
        msg.attach_alternative(html, "text/html")
        msg.send()

        # Retrieve stored email, and it was linked to the CL user.
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(stored_email[0].user_id, user_email.id)

        # Update user email address
        user_email.email = "new_address@courtlistener.com"
        user_email.save()
        # Compose message from stored message and send.
        message = stored_email[0].convert_to_email_multipart()
        message.send()
        # Confirm if second email is sent
        self.assertEqual(len(mail.outbox), 2)

        message_sent = mail.outbox[1]
        message = message_sent.message()

        plaintext_body, html_body = get_email_body(message)

        # Compare second message sent with the original message content
        self.assertEqual(message_sent.subject, "This is the subject")
        self.assertEqual(plaintext_body, "Body goes here\n")
        self.assertEqual(html_body, "<p>Body goes here</p>\n")
        self.assertEqual(message_sent.from_email, "testing@courtlistener.com")
        self.assertEqual(message_sent.to, ["new_address@courtlistener.com"])
        self.assertEqual(message_sent.bcc, [])
        self.assertEqual(
            message_sent.reply_to, ["reply_success@simulator.amazonses.com"]
        )
        self.assertTrue(message_sent.extra_headers["X-CL-ID"])
        self.assertTrue(message_sent.extra_headers["X-Entity-Ref-ID"])

    def test_compose_message_from_db_no_cl_user(self) -> None:
        """This test checks if we can compose a message from the stored message and check if the message doesn't have a related user we send it to the message's original recipient."""
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["anon_address@courtlistener.com"],
            bcc=["bcc_success@simulator.amazonses.com"],
            headers={"X-Entity-Ref-ID": "9598e6b0-d88c-488e"},
        )
        email.send()

        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        message = stored_email[0].convert_to_email_multipart()
        message.send()

        # Confirm if the second email is sent and compare its content.
        self.assertEqual(len(mail.outbox), 2)
        message_sent = mail.outbox[1]
        message = message_sent.message()
        plaintext_body, html_body = get_email_body(message)
        self.assertEqual(message_sent.subject, "This is the subject")
        self.assertEqual(plaintext_body, "Body goes here\n")
        self.assertEqual(message_sent.from_email, "testing@courtlistener.com")
        self.assertEqual(message_sent.to, ["anon_address@courtlistener.com"])

    def test_enqueue_email_backoff_event(self) -> None:
        """This test checks if an email is properly enqueued when the recipient's email address is under a backoff event waiting period and we send more messages to the user."""
        # Create a backoff event for bounce@simulator.amazonses.com
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )

        email.send()

        # Email is sent
        self.assertEqual(len(mail.outbox), 0)

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 1)
        self.assertEqual(
            stored_email[0].to, ["bounce@simulator.amazonses.com"]
        )

        # Check the message is queued
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 1)

        # The message should be enqueued as ENQUEUED status since there wasn't
        # a previous ENQUEUED message.
        self.assertEqual(failed_email[0].status, STATUS_TYPES.ENQUEUED)
        self.assertEqual(failed_email[0].stored_email.pk, stored_email[0].pk)

        # Send another message
        email = EmailMessage(
            "This is the subject two",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email.send()

        # This time since the recipient is under a backoff waiting period and
        # it already has a ENQUEUE message, following messages are going to be
        # enqueued in a WAITING status.

        # Email is not sent
        self.assertEqual(len(mail.outbox), 0)

        # Retrieve stored email
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 2)

        # Check the email is queued, now we have two FailedEmail objects.
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 2)

        # Confirm if the second FailedEmail object status is WAITING
        failed_email = FailedEmail.objects.filter(status=STATUS_TYPES.WAITING)
        self.assertEqual(failed_email[0].status, STATUS_TYPES.WAITING)
        self.assertEqual(failed_email[0].stored_email.pk, stored_email[1].pk)

    def test_enqueue_email_soft_bounce(self) -> None:
        """This test checks if we can queue a message properly after receiving a soft bounce notification."""
        # Send a message
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email.send()

        email_2 = EmailMessage(
            "This is the subject 2",
            "Body goes here 2",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_2.send()

        # Emails are sent
        self.assertEqual(len(mail.outbox), 2)
        # Retrieve the stored messages and update its message_id for testing
        stored_emails = list(EmailSent.objects.all().order_by("pk"))
        stored_emails[0].message_id = "5e9b3e8e-93c8-497f-abd4-00f6ddd566f0"
        stored_emails[0].save()

        stored_emails[1].message_id = "6e9b3e8f-93c8-497f-abd4-00f6ddd566f1"
        stored_emails[1].save()

        self.assertEqual(
            stored_emails[0].to, ["bounce@simulator.amazonses.com"]
        )
        self.assertEqual(
            str(stored_emails[0].message_id),
            "5e9b3e8e-93c8-497f-abd4-00f6ddd566f0",
        )
        self.assertEqual(
            str(stored_emails[1].message_id),
            "6e9b3e8f-93c8-497f-abd4-00f6ddd566f1",
        )

        # Create a backoff event for bounce@simulator.amazonses.com and
        # Message ID: 5e9b3e8e-93c8-497f-abd4-00f6ddd566f0
        self.send_signal(
            self.soft_bounce_with_id_asset, "bounce", signals.bounce_received
        )

        # Check the soft bounce message related is queued
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 1)

        self.assertEqual(failed_email[0].status, STATUS_TYPES.ENQUEUED)
        self.assertEqual(failed_email[0].stored_email.pk, stored_emails[0].pk)

        # Send another bounce notification for the same recipient
        # the related message has to be created as a WAITING status since we
        # have already an ENQUEUED message.
        # Message ID: 6e9b3e8f-93c8-497f-abd4-00f6ddd566f1
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        # Check the message is queued
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 2)

        failed_email = FailedEmail.objects.filter(status=STATUS_TYPES.WAITING)
        self.assertEqual(failed_email[0].status, STATUS_TYPES.WAITING)
        self.assertEqual(failed_email[0].stored_email.pk, stored_emails[1].pk)

    def test_enqueue_email_soft_bounce_duplicates(self) -> None:
        """This test checks if we receive a bounce event for the same message two or more times, we avoid duplicating FailedEmail objects."""
        # Send a message
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email.send()
        # Email is sent
        self.assertEqual(len(mail.outbox), 1)

        # Retrieve the stored message and update its message_id for testing
        stored_email = EmailSent.objects.all()[0]
        stored_email.message_id = "5e9b3e8e-93c8-497f-abd4-00f6ddd566f0"
        stored_email.save()

        self.assertEqual(stored_email.to, ["bounce@simulator.amazonses.com"])
        self.assertEqual(
            str(stored_email.message_id),
            "5e9b3e8e-93c8-497f-abd4-00f6ddd566f0",
        )

        # Create a backoff event for bounce@simulator.amazonses.com and
        # Message ID: 5e9b3e8e-93c8-497f-abd4-00f6ddd566f0
        self.send_signal(
            self.soft_bounce_with_id_asset, "bounce", signals.bounce_received
        )

        # Check the soft bounce message related is queued
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 1)

        self.assertEqual(failed_email[0].status, STATUS_TYPES.ENQUEUED)
        self.assertEqual(failed_email[0].stored_email.pk, stored_email.pk)

        # Send another bounce notification for the same recipient and same
        # message_id, the FailedEmail object shouldn't be duplicated
        self.send_signal(
            self.soft_bounce_with_id_asset, "bounce", signals.bounce_received
        )

        # If the message with the same ID has already been queued, avoid
        # creating one more FailedEmail object.
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 1)

    def test_enqueue_email_after_check_deliverability(self) -> None:
        """This test checks if after a successful deliverability recipient's check WAITING failed messages are properly scheduled to be retried. And we can send it."""
        # Create a backoff event for bounce@simulator.amazonses.com
        self.send_signal(
            self.soft_bounce_asset, "bounce", signals.bounce_received
        )

        email_1 = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_1.send()

        email_2 = EmailMessage(
            "This is the subject 2",
            "Body goes here 2",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_2.send()

        email_3 = EmailMessage(
            "This is the subject 3",
            "Body goes here 3",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_3.send()

        # Messages are not sent
        self.assertEqual(len(mail.outbox), 0)

        # Retrieve stored email and compare content
        stored_email = EmailSent.objects.all()
        self.assertEqual(stored_email.count(), 3)
        self.assertEqual(
            stored_email[0].to, ["bounce@simulator.amazonses.com"]
        )

        # Messages are queued, one in ENQUEUED status and two in WAITING.
        failed_email_enqueued = FailedEmail.objects.filter(
            status=STATUS_TYPES.ENQUEUED
        )
        self.assertEqual(failed_email_enqueued.count(), 1)
        self.assertEqual(
            failed_email_enqueued[0].status, STATUS_TYPES.ENQUEUED
        )
        self.assertEqual(
            failed_email_enqueued[0].stored_email.pk, stored_email[0].pk
        )
        failed_email_waiting = FailedEmail.objects.filter(
            status=STATUS_TYPES.WAITING
        )
        self.assertEqual(failed_email_waiting.count(), 2)

        # Fake time 30 minutes after ENQUEUED FailedEmail was created
        fake_now_1 = now() + timedelta(minutes=30)
        with time_machine.travel(fake_now_1, tick=False):
            # Check recipient's deliverability and send failed emails
            handle_failing_emails()

        # After the deliverability check/send failed email, no new FailedEmail
        # is enqueued for delivery or sent since it's not time for it.
        self.assertEqual(failed_email_enqueued.count(), 1)
        self.assertEqual(failed_email_waiting.count(), 2)
        self.assertEqual(len(mail.outbox), 0)

        # Fake time, 1 hour before meeting the DELIVERABILITY_THRESHOLD time
        first_retry_future_time = 1 + settings.DELIVERABILITY_THRESHOLD
        fake_now_2 = now() + timedelta(hours=first_retry_future_time)
        with time_machine.travel(fake_now_2, tick=False):
            # Check recipient's deliverability and send failed emails
            handle_failing_emails()

        # After the deliverability check/send failed email, no new FailedEmail
        # are enqueued for delivery since it's not time for it. Only the
        # ENQUEUED FailedEmai is sent and marked as SUCCESSFUL.
        failed_email_successful = FailedEmail.objects.filter(
            status=STATUS_TYPES.SUCCESSFUL
        )
        # 1 FailedEmail now in SUCCESSFUL status
        self.assertEqual(failed_email_successful.count(), 1)
        # 1 FailedEmail is sent.
        self.assertEqual(len(mail.outbox), 1)
        # 2 FailedEmails continue in WAITING status
        self.assertEqual(failed_email_waiting.count(), 2)

        # Fake time, meeting the DELIVERABILITY_THRESHOLD time
        first_retry_future_time = 2 + settings.DELIVERABILITY_THRESHOLD
        fake_now_3 = now() + timedelta(hours=first_retry_future_time)
        with time_machine.travel(fake_now_3, tick=False):
            # Check recipient's deliverability and send failed emails
            handle_failing_emails()

        # After the deliverability check/send failed email, WAITING FailedEmail
        # are ENQUEUED_DELIVERY, sent them and marked as SUCCESSFUL.
        self.assertEqual(failed_email_successful.count(), 3)
        self.assertEqual(len(mail.outbox), 3)

    def test_retry_datetime(self) -> None:
        """This test checks that retry times are properly computed."""
        # Send a message
        email = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email.send()
        # Retrieve stored email and update message_id for testing
        stored_email = EmailSent.objects.all()[0]
        stored_email.message_id = "5e9b3e8e-93c8-497f-abd4-00f6ddd566f0"
        stored_email.save()

        # Create a backoff event for bounce@simulator.amazonses.com and
        # Message ID: 5e9b3e8e-93c8-497f-abd4-00f6ddd566f0
        self.send_signal(
            self.soft_bounce_with_id_asset, "bounce", signals.bounce_received
        )

        # Now we have one ENQUEUE FailedEmail object
        failed_email = FailedEmail.objects.all()
        self.assertEqual(failed_email.count(), 1)
        self.assertEqual(failed_email[0].status, STATUS_TYPES.ENQUEUED)

        backoff = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )

        # ENQUEUE FailedEmail object should be scheduled for one minute after
        # the backoff event expires
        self.assertEqual(
            failed_email[0].next_retry_date,
            backoff[0].next_retry_date + timedelta(milliseconds=60_000),
        )

        # Send 3 more messages that are going to be enqueued
        email_1 = EmailMessage(
            "This is the subject",
            "Body goes here",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_1.send()

        email_2 = EmailMessage(
            "This is the subject 2",
            "Body goes here 2",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_2.send()

        email_3 = EmailMessage(
            "This is the subject 2",
            "Body goes here 2",
            "testing@courtlistener.com",
            ["bounce@simulator.amazonses.com"],
        )
        email_3.send()

        failed_email = FailedEmail.objects.filter(status=STATUS_TYPES.WAITING)
        self.assertEqual(failed_email.count(), 3)

        # Fake time DELIVERABILITY_THRESHOLD hours after backoff event expires
        first_retry_future_time = 2 + settings.DELIVERABILITY_THRESHOLD
        fake_now_1 = now() + timedelta(hours=first_retry_future_time)
        with time_machine.travel(fake_now_1, tick=False):
            # Check recipient's deliverability and send failed emails
            handle_failing_emails()
            fake_now_time = now()

        # WAITING FailedEmail objects were scheduled with
        # ENQUEUED_DELIVERY status and then sent, now in SUCCESSFUL status
        failed_email = FailedEmail.objects.filter(
            status=STATUS_TYPES.SUCCESSFUL
        ).order_by("next_retry_date")
        self.assertEqual(failed_email.count(), 4)

        # Failed messages after a successful deliverability recipient's check
        # should be granted to be sent from now()
        expected_datetime = fake_now_time

        self.assertEqual(
            failed_email[1].next_retry_date.strftime("%Y-%m-%d %H:%M:%S"),
            expected_datetime.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.assertEqual(
            failed_email[2].next_retry_date.strftime("%Y-%m-%d %H:%M:%S"),
            expected_datetime.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.assertEqual(
            failed_email[3].next_retry_date.strftime("%Y-%m-%d %H:%M:%S"),
            expected_datetime.strftime("%Y-%m-%d %H:%M:%S"),
        )


class EmailBrokenTest(ESIndexTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.hard_bounce_asset = load_test_asset("hard_bounce.json")
        cls.complaint_asset = load_test_asset("complaint.json")
        cls.no_email_hard_bounce_asset = load_test_asset(
            "no_email_hard_bounce.json"
        )
        cls.mail_box_full_soft_bounce_asset = load_test_asset(
            "mail_box_full_soft_bounce.json"
        )
        cls.msg_large_bounce_asset = load_test_asset("msg_large_bounce.json")
        cls.user = UserFactory()

    async def send_signal(self, test_asset, event_name, signal) -> None:
        """Function to dispatch signal that mocks a SNS notification event.

        Args:
            test_asset: the json object that contains notification
            event_name: the signal event name
            signal: the signal corresponding to the event
        """
        # Prepare parameters
        message = json.loads(test_asset["Message"])
        mail_obj = message.get("mail")
        event_obj = message.get(event_name, {})

        # Send signal
        signal_kwargs = dict(
            sender=self,
            mail_obj=mail_obj,
            raw_message=test_asset,
        )
        signal_kwargs[f"{event_name}_obj"] = event_obj
        await sync_to_async(signal.send)(**signal_kwargs)

    async def test_multiple_bounce_subtypes(self) -> None:
        """This test checks if we can assign properly the bounce subtype for EmailFlag objects."""
        # Trigger a hard bounce notification event
        await self.send_signal(
            self.no_email_hard_bounce_asset, "bounce", signals.bounce_received
        )
        email_ban = await EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        ).afirst()
        # The bounce subtype should be NOEMAIL
        self.assertEqual(
            email_ban.notification_subtype, EMAIL_NOTIFICATIONS.NO_EMAIL
        )

        # Trigger a soft bounce notification event
        await self.send_signal(
            self.mail_box_full_soft_bounce_asset,
            "bounce",
            signals.bounce_received,
        )
        backoff_event = await EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        ).afirst()
        # The bounce subtype should be MAILBOXFULL
        self.assertEqual(
            backoff_event.notification_subtype,
            EMAIL_NOTIFICATIONS.MAILBOX_FULL,
        )

    async def test_broken_email_address_banner(self) -> None:
        """This test checks if soft and hard bounces events properly trigger a broken email address banner, a Permanent broken email address banner overrides a previous Transient broken banner."""
        path = reverse("show_results")
        # An anonymous user should never see the broken email banner.
        r = await self.async_client.get(path)
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)

        user = self.user
        user.email = "bounce@simulator.amazonses.com"
        user.password = make_password("password")
        await user.asave()
        # Authenticate user
        await self.async_client.alogin(
            username=user.username, password="password"
        )
        r = await self.async_client.get(path)

        # The user's email has no problems, no banner showed
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)

        # Trigger a soft bounce notification event
        await self.send_signal(
            self.mail_box_full_soft_bounce_asset,
            "bounce",
            signals.bounce_received,
        )
        backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        self.assertEqual(await backoff_event.acount(), 1)
        r = await self.async_client.get(path)

        # A mail_box_full soft bounce event should trigger a Transient broken
        # email banner, we have a msg and no EMAIL_BAN_PERMANENT
        self.assertEqual(r.context.get("EMAIL_BAN_PERMANENT"), False)
        self.assertNotEqual(r.context.get("EMAIL_BAN_REASON"), None)

        # Trigger a hard bounce notification event
        await self.send_signal(
            self.hard_bounce_asset, "bounce", signals.bounce_received
        )
        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )
        self.assertEqual(await email_ban.acount(), 1)
        r = await self.async_client.get(path)
        # A hard bounce event should trigger a Permanent broken
        # email banner, we have a msg and EMAIL_BAN_PERMANENT
        self.assertNotEqual(r.context.get("EMAIL_BAN_REASON"), None)
        self.assertEqual(r.context.get("EMAIL_BAN_PERMANENT"), True)

    async def test_broken_email_banner_complaint(self) -> None:
        """This test checks if a complaint notification properly triggers a Permanent broken email banner."""
        path = reverse("show_results")
        user = self.user
        user.email = "complaint@simulator.amazonses.com"
        user.password = make_password("password")
        await user.asave()
        await self.async_client.alogin(
            username=user.username, password="password"
        )
        r = await self.async_client.get(path)
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)

        # Trigger a complaint notification event
        await self.send_signal(
            self.complaint_asset, "complaint", signals.complaint_received
        )
        email_ban = EmailFlag.objects.filter(
            email_address="complaint@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )
        self.assertEqual(await email_ban.acount(), 1)
        r = await self.async_client.get(path)
        # A complaint event should trigger a Permanent broken
        # email banner, we have a msg and EMAIL_BAN_PERMANENT
        self.assertNotEqual(r.context.get("EMAIL_BAN_REASON"), None)
        self.assertEqual(r.context.get("EMAIL_BAN_PERMANENT"), True)

    async def test_broken_email_address_banner_first_permanent(self) -> None:
        """This test checks if a Permanent broken email event comes first than Transient broken email event, Permanent banner will be prioritized, also checks if users change their email address the email broken banner should disappear."""
        path = reverse("show_results")
        user = self.user
        user.email = "bounce@simulator.amazonses.com"
        user.password = make_password("password")
        await user.asave()
        # Authenticate user
        await self.async_client.alogin(
            username=user.username, password="password"
        )
        r = await self.async_client.get(path)
        # The user's email has no problems, no banner showed
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)

        # Trigger a hard bounce notification event
        await self.send_signal(
            self.hard_bounce_asset, "bounce", signals.bounce_received
        )
        email_ban = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BAN,
        )
        self.assertEqual(await email_ban.acount(), 1)
        r = await self.async_client.get(path)
        # A hard bounce event should trigger a Permanent broken
        # email banner, we have a msg and EMAIL_BAN_PERMANENT
        self.assertNotEqual(r.context.get("EMAIL_BAN_REASON"), None)
        self.assertEqual(r.context.get("EMAIL_BAN_PERMANENT"), True)

        # Trigger a soft bounce notification event
        await self.send_signal(
            self.mail_box_full_soft_bounce_asset,
            "bounce",
            signals.bounce_received,
        )
        backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        self.assertEqual(await backoff_event.acount(), 1)
        r = await self.async_client.get(path)
        # A backoff event is created but the Permanent broken email banner is
        # prioritized
        self.assertNotEqual(r.context.get("EMAIL_BAN_REASON"), None)
        self.assertEqual(r.context.get("EMAIL_BAN_PERMANENT"), True)

        # Simulate user changes their email address to solve the Permanent
        # email error.
        user.email = "new@simulator.amazonses.com"
        await user.asave()
        await self.async_client.alogin(
            username=user.username, password="password"
        )

        r = await self.async_client.get(path)
        # The broken email banner is gone
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)

    async def test_broken_email_banner_backoff_expired(self) -> None:
        """This test checks if once a backoff event expires it deactivates the Transient broken email banner."""
        path = reverse("show_results")
        user = self.user
        user.email = "bounce@simulator.amazonses.com"
        user.password = make_password("password")
        await user.asave()
        await self.async_client.alogin(
            username=user.username, password="password"
        )
        r = await self.async_client.get(path)
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)

        # Trigger a soft bounce notification event
        await self.send_signal(
            self.mail_box_full_soft_bounce_asset,
            "bounce",
            signals.bounce_received,
        )
        backoff_event = EmailFlag.objects.filter(
            email_address="bounce@simulator.amazonses.com",
            flag_type=FLAG_TYPES.BACKOFF,
        )
        self.assertEqual(await backoff_event.acount(), 1)
        r = await self.async_client.get(path)

        # A mail_box_full soft bounce event should trigger a Transient broken
        # email banner, we have a msg and no EMAIL_BAN_PERMANENT
        self.assertEqual(r.context.get("EMAIL_BAN_PERMANENT"), False)
        self.assertNotEqual(r.context.get("EMAIL_BAN_REASON"), None)

        # Update next_retry_date two hours behind to simulate backoff event is
        # expired
        await backoff_event.aupdate(next_retry_date=now() - timedelta(hours=2))

        r = await self.async_client.get(path)
        # The broken email banner is gone
        self.assertEqual(r.context.get("EMAIL_BAN_REASON"), None)


class MockResponse:
    """A class to Mock API response."""

    def __init__(self, json_data, status_code):
        self.json_data = json_data
        self.status_code = status_code

    def json(self):
        return self.json_data


class WebhooksHTMXTests(APITestCase):
    """Check that API CRUD operations are working well for search webhooks."""

    @classmethod
    def setUpTestData(cls):
        cls.user_1 = UserFactory()
        cls.user_2 = UserFactory()

    def setUp(self) -> None:
        self.webhook_path = reverse("webhooks-list")
        self.client = make_session_client(self.user_1.pk)
        self.client_2 = make_session_client(self.user_2.pk)

    def tearDown(cls):
        Webhook.objects.all().delete()

    async def make_a_webhook(
        self,
        client,
        url="https://example.com",
        event_type=WebhookEventType.DOCKET_ALERT,
        enabled=True,
        version=WebhookVersions.v1,
    ):
        data = {
            "url": url,
            "event_type": event_type,
            "enabled": enabled,
            "version": version,
        }
        return await client.post(self.webhook_path, data)

    async def test_make_an_webhook(self) -> None:
        """Can we make a webhook?"""
        # Make a webhook
        webhooks = Webhook.objects.all()
        response = await self.make_a_webhook(self.client)
        self.assertEqual(await webhooks.acount(), 1)
        self.assertEqual(response.status_code, HTTPStatus.CREATED)

        # New or updated webhook notification for admins should go out
        self.assertEqual(len(mail.outbox), 1)
        message_sent = mail.outbox[0]
        self.assertIn("A webhook was created", message_sent.subject)

    async def test_make_an_http_webhook_fails(self) -> None:
        """Can we avoid creating an HTTP webhook endpoint?"""
        # Make a webhook
        webhooks = Webhook.objects.all()
        response = await self.make_a_webhook(
            self.client, url="http://example.com"
        )
        # No webhook should be created since we don't allow HTTP endpoints.
        self.assertEqual(await webhooks.acount(), 0)
        self.assertEqual(response.status_code, HTTPStatus.OK)

    async def test_list_users_webhooks(self) -> None:
        """Can we list user's own webhooks?"""
        # Make a webhook for user_1
        await self.make_a_webhook(self.client)

        webhook_path_list = reverse(
            "webhooks-list",
            kwargs={"format": "html"},
        )
        # Get the webhooks for user_1
        response = await self.client.get(webhook_path_list)
        self.assertEqual(response.status_code, HTTPStatus.OK)

    async def test_delete_webhook(self) -> None:
        """Can we delete a webhook?

        Avoid users from deleting other users' webhooks.
        """
        # Make two webhooks for user_1
        await self.make_a_webhook(
            self.client, event_type=WebhookEventType.DOCKET_ALERT
        )
        await self.make_a_webhook(
            self.client, event_type=WebhookEventType.SEARCH_ALERT
        )

        webhooks = Webhook.objects.all()
        self.assertEqual(await webhooks.acount(), 2)

        webhooks_first = await webhooks.afirst()
        webhook_1_path_detail = reverse(
            "webhooks-detail",
            kwargs={"pk": webhooks_first.pk, "format": "json"},
        )

        # Delete the webhook for user_1
        response = await self.client.delete(webhook_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NO_CONTENT)
        self.assertEqual(await webhooks.acount(), 1)

        webhooks_first = await webhooks.afirst()
        webhook_2_path_detail = reverse(
            "webhooks-detail",
            kwargs={"pk": webhooks_first.pk, "format": "json"},
        )

        # user_2 tries to delete a user_1 webhook, it should fail
        response = await self.client_2.delete(webhook_2_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(await webhooks.acount(), 1)

    async def test_webhook_detail(self) -> None:
        """Can we get the details of a webhook?

        Avoid users from getting other users' webhooks.
        """
        # Make one webhook for user_1
        await self.make_a_webhook(self.client)
        webhooks = Webhook.objects.all()
        self.assertEqual(await webhooks.acount(), 1)
        webhooks_first = await webhooks.afirst()
        webhook_1_path_detail = reverse(
            "webhooks-detail",
            kwargs={"pk": webhooks_first.pk, "format": "html"},
        )

        # Get the webhook detail for user_1
        response = await self.client.get(webhook_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # user_2 tries to get user_1 webhook, it should fail
        response = await self.client_2.get(webhook_1_path_detail)
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    async def test_webhook_update(self) -> None:
        """Can we update a webhook?"""
        # Make one webhook for user_1
        await self.make_a_webhook(self.client)
        webhooks = Webhook.objects.all()
        self.assertEqual(await webhooks.acount(), 1)

        # New or updated webhook notification for admins should go out
        self.assertEqual(len(mail.outbox), 1)
        message_sent = mail.outbox[0]
        self.assertIn("A webhook was created", message_sent.subject)

        webhooks_first = await webhooks.afirst()
        webhook_1_path_detail = reverse(
            "webhooks-detail",
            kwargs={"pk": webhooks_first.pk, "format": "json"},
        )

        # Update the webhook
        data_updated = {
            "url": "https://example.com/updated",
            "event_type": webhooks_first.event_type,
            "enabled": webhooks_first.enabled,
            "version": webhooks_first.version,
        }
        response = await self.client.put(webhook_1_path_detail, data_updated)

        # Check that the webhook was updated
        self.assertEqual(response.status_code, HTTPStatus.OK)
        webhooks_first = await webhooks.afirst()
        self.assertEqual(webhooks_first.url, "https://example.com/updated")

        # New or updated webhook notification for admins should go out
        self.assertEqual(len(mail.outbox), 2)
        message_sent = mail.outbox[1]
        self.assertIn("A webhook was updated", message_sent.subject)

    async def test_send_webhook_test(self) -> None:
        """Can we send a test webhook event?"""
        # Make one webhook for user_1
        await self.make_a_webhook(self.client)
        webhooks = Webhook.objects.all()
        self.assertEqual(await webhooks.acount(), 1)

        webhooks_first = await webhooks.afirst()
        webhook_1_path_test = reverse(
            "webhooks-test-webhook",
            kwargs={"pk": webhooks_first.pk, "format": "json"},
        )
        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockPostResponse(
                200, mock_raw=True
            ),
        ):
            response = await self.client.post(webhook_1_path_test, {})
        # Compare the test webhook event data.
        self.assertEqual(response.status_code, HTTPStatus.OK)
        webhook_event = WebhookEvent.objects.all().order_by("date_created")
        webhook_event_first = await webhook_event.afirst()
        self.assertEqual(webhook_event_first.status_code, HTTPStatus.OK)
        self.assertEqual(webhook_event_first.debug, True)
        self.assertEqual(
            webhook_event_first.content["payload"]["results"][0]["id"],
            2208776613,
        )

        with mock.patch(
            "cl.api.webhooks.requests.post",
            side_effect=lambda *args, **kwargs: MockPostResponse(
                500, mock_raw=True
            ),
        ):
            response = await self.client.post(webhook_1_path_test, {})
        # Compare the test webhook event data.
        self.assertEqual(await webhook_event.acount(), 2)
        webhook_event_last = await webhook_event.select_related(
            "webhook"
        ).alast()
        self.assertEqual(
            webhook_event_last.status_code, HTTPStatus.INTERNAL_SERVER_ERROR
        )
        self.assertEqual(webhook_event_last.debug, True)
        self.assertEqual(
            webhook_event_last.content["payload"]["results"][0]["id"],
            2208776613,
        )
        # Webhook failure count shouldn't be increased by a webhook test event
        self.assertEqual(webhook_event_last.webhook.failure_count, 0)

    @override_settings(SCOTUS_ALERT_WEBHOOKS_ENABLED=True)
    async def test_docket_alert_webhook_test_source(self) -> None:
        """Only v3 docket alert test events have a source, like real events."""
        expected_sources = {
            WebhookVersions.v2: None,
            WebhookVersions.v3: reverse(
                "docketentry-list", kwargs={"version": "v4"}
            ),
        }
        for version, source in expected_sources.items():
            with self.subTest(version=version):
                await Webhook.objects.all().adelete()
                await WebhookEvent.objects.all().adelete()
                await self.make_a_webhook(self.client, version=version)
                webhook_pk = await Webhook.objects.values_list(
                    "pk", flat=True
                ).aget()
                webhook_test_path = reverse(
                    "webhooks-test-webhook",
                    kwargs={"pk": webhook_pk, "format": "json"},
                )
                with mock.patch(
                    "cl.api.webhooks.requests.post",
                    side_effect=lambda *args, **kwargs: MockPostResponse(
                        200, mock_raw=True
                    ),
                ):
                    await self.client.post(webhook_test_path, {})

                content = await WebhookEvent.objects.values_list(
                    "content", flat=True
                ).aget()
                self.assertEqual(content["payload"].get("source"), source)

    @override_settings(SCOTUS_ALERT_WEBHOOKS_ENABLED=True)
    async def test_search_alert_webhook_test_scotus_fields(self) -> None:
        """Only v3 search alert test events have the SCOTUS fields, like real events: capital_case on the docket, uids on its documents."""
        for version in (WebhookVersions.v2, WebhookVersions.v3):
            with self.subTest(version=version):
                await Webhook.objects.all().adelete()
                await WebhookEvent.objects.all().adelete()
                await self.make_a_webhook(
                    self.client,
                    event_type=WebhookEventType.SEARCH_ALERT,
                    version=version,
                )
                webhook_pk = await Webhook.objects.values_list(
                    "pk", flat=True
                ).aget()
                webhook_test_path = reverse(
                    "webhooks-test-webhook",
                    kwargs={"pk": webhook_pk, "format": "json"},
                )
                with mock.patch(
                    "cl.api.webhooks.requests.post",
                    side_effect=lambda *args, **kwargs: MockPostResponse(
                        200, mock_raw=True
                    ),
                ):
                    await self.client.post(webhook_test_path, {})

                content = await WebhookEvent.objects.values_list(
                    "content", flat=True
                ).aget()
                (result,) = content["payload"]["results"]
                if version == WebhookVersions.v2:
                    self.assertEqual(
                        {"capital_case", "uid", "docket_entry_uid"}
                        & set(result),
                        set(),
                    )
                    continue
                self.assertIn("capital_case", result)
                (doc,) = result["recap_documents"]
                self.assertLessEqual({"uid", "docket_entry_uid"}, set(doc))
                self.assertNotIn("capital_case", doc)

    @override_settings(SCOTUS_ALERT_WEBHOOKS_ENABLED=True)
    async def test_send_webhook_test_all_types(self) -> None:
        """Can we send a webhook test event for all webhook types?"""
        test_cases = {
            f"{event_type.label} - {version.label}": {
                "event_type": event_type,
                "version": version,
            }
            for event_type, version in product(
                WebhookEventType, WebhookVersions
            )
        }

        for label, params in test_cases.items():
            with self.subTest(label=label):
                await Webhook.objects.all().adelete()
                await WebhookEvent.objects.all().adelete()
                await self.make_a_webhook(
                    self.client,
                    event_type=params["event_type"],
                    version=params["version"],
                )
                webhooks = Webhook.objects.all()
                self.assertEqual(await webhooks.acount(), 1)

                webhooks_first = await webhooks.afirst()
                webhook_1_path_test = reverse(
                    "webhooks-test-webhook",
                    kwargs={"pk": webhooks_first.pk, "format": "json"},
                )
                with mock.patch(
                    "cl.api.webhooks.requests.post",
                    side_effect=lambda *args, **kwargs: MockPostResponse(
                        200, mock_raw=True
                    ),
                ):
                    response = await self.client.post(webhook_1_path_test, {})
                # Compare the test webhook event data.
                self.assertEqual(response.status_code, HTTPStatus.OK)
                webhook_event = WebhookEvent.objects.all().order_by(
                    "date_created"
                )
                webhook_event_first = await webhook_event.afirst()
                self.assertEqual(
                    webhook_event_first.status_code, HTTPStatus.OK
                )
                self.assertEqual(webhook_event_first.debug, True)

    async def test_list_webhook_events(self) -> None:
        """Can we list the user's webhook events?"""
        da_webhook = await sync_to_async(WebhookFactory)(
            user=self.user_2,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/",
            enabled=True,
        )
        await sync_to_async(WebhookEventFactory)(
            webhook=da_webhook,
        )

        webhook_event_path_list = reverse(
            "webhook_events-list",
            kwargs={"format": "html"},
        )

        webhooks = Webhook.objects.all()
        self.assertEqual(await webhooks.acount(), 1)

        # Get the webhooks for user_1
        response = await self.client.get(webhook_event_path_list)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # There shouldn't be results for user_1
        self.assertEqual(response.content.strip(), b"")

        sa_webhook = await sync_to_async(WebhookFactory)(
            user=self.user_1,
            event_type=WebhookEventType.SEARCH_ALERT,
            url="https://example.com/",
            enabled=True,
        )
        await sync_to_async(WebhookEventFactory)(
            webhook=sa_webhook,
        )

        self.assertEqual(await webhooks.acount(), 2)

        # Get the webhooks for user_1
        response = await self.client.get(webhook_event_path_list)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # There should be results for user_1
        self.assertNotEqual(response.content.strip(), b"")

    async def test_get_available_webhook_versions(self) -> None:
        """Can we get users available versions for a webhook event type?"""
        await sync_to_async(WebhookFactory)(
            user=self.user_2,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/",
            version=WebhookVersions.v1,
            enabled=True,
        )

        available_versions_path = reverse(
            "webhooks-get-available-versions",
            kwargs={"format": "html"},
        )
        webhooks = Webhook.objects.all()
        self.assertEqual(await webhooks.acount(), 1)

        # Test without event_type parameter
        response = await self.client.get(available_versions_path)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # No version choices
        self.assertIn("Select an event type first", response.content.decode())

        # Test with event_type parameter for user_1 (no existing webhooks)
        response = await self.client.get(
            available_versions_path,
            {"event_type": WebhookEventType.DOCKET_ALERT},
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # Should return all versions available (1,2)
        self.assertIn('value="1"', response.content.decode())
        self.assertIn('value="2"', response.content.decode())

        # Create a webhook with version 1 for user_1
        await sync_to_async(WebhookFactory)(
            user=self.user_1,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/",
            version=WebhookVersions.v1,
            enabled=True,
        )
        self.assertEqual(await webhooks.acount(), 2)

        # Test with event_type parameter for user_1 (has webhook with version 1)
        response = await self.client.get(
            available_versions_path,
            {"event_type": WebhookEventType.DOCKET_ALERT},
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # Should return  only version 2 available
        self.assertNotIn('value="1"', response.content.decode())
        self.assertIn('value="2"', response.content.decode())

        # Test with a different event_type
        response = await self.client.get(
            available_versions_path,
            {"event_type": WebhookEventType.SEARCH_ALERT},
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # Should return all versions available for SEARCH_ALERT event type
        self.assertIn('value="1"', response.content.decode())
        self.assertIn('value="2"', response.content.decode())

    async def test_webhook_v3_behind_scotus_webhooks_setting(self) -> None:
        """Is v3 offered and accepted only when SCOTUS webhooks are on?"""
        available_versions_path = reverse(
            "webhooks-get-available-versions",
            kwargs={"format": "html"},
        )
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                override_settings(SCOTUS_ALERT_WEBHOOKS_ENABLED=enabled),
            ):
                await Webhook.objects.all().adelete()
                response = await self.client.get(
                    available_versions_path,
                    {"event_type": WebhookEventType.DOCKET_ALERT},
                )
                content = response.content.decode()
                self.assertIn('value="2"', content)
                self.assertEqual('value="3"' in content, enabled)

                response = await self.make_a_webhook(
                    self.client, version=WebhookVersions.v3
                )
                self.assertEqual(
                    response.status_code,
                    HTTPStatus.CREATED if enabled else HTTPStatus.OK,
                )
                self.assertEqual(
                    await Webhook.objects.filter(
                        version=WebhookVersions.v3
                    ).aexists(),
                    enabled,
                )

    async def test_existing_v3_webhook_editable_when_scotus_off(self) -> None:
        """Can a v3 webhook still be updated once SCOTUS webhooks are off?"""
        webhook = await sync_to_async(WebhookFactory)(
            user=self.user_1,
            event_type=WebhookEventType.DOCKET_ALERT,
            url="https://example.com/",
            version=WebhookVersions.v3,
            enabled=True,
        )
        webhook_path = reverse(
            "webhooks-detail", kwargs={"pk": webhook.pk, "format": "json"}
        )
        response = await self.client.put(
            webhook_path,
            {
                "url": "https://example.com/new",
                "event_type": WebhookEventType.DOCKET_ALERT,
                "enabled": True,
                "version": WebhookVersions.v3,
            },
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        await webhook.arefresh_from_db()
        self.assertEqual(webhook.url, "https://example.com/new")


class GetSelectableWebhookVersionsTest(SimpleTestCase):
    """Tests for get_selectable_webhook_versions."""

    def test_gated_versions(self) -> None:
        """Are the gated version and later ones left out until enabled?"""
        all_versions = list(WebhookVersions.choices)
        test_cases = [
            ("no gate", None, False, all_versions),
            ("gate enabled", WebhookVersions.v2, True, all_versions),
            (
                "gate disabled",
                WebhookVersions.v2,
                False,
                [(WebhookVersions.v1, "v1")],
            ),
        ]
        for label, gated_version, enabled, expected in test_cases:
            with self.subTest(label):
                self.assertEqual(
                    get_selectable_webhook_versions(gated_version, enabled),
                    expected,
                )


@override_settings(DEVELOPMENT=False)
@patch("cl.users.tasks.NeonClient")
class NeonAccountCreationTest(TestCase):
    async def test_can_send_email_for_multiple_neon_accounts(
        self, mock_neon_client
    ) -> None:
        """Tests whether we can send the email notification when multiple neon accounts are found."""
        # mock the search_account_by_email method to return array with two elements
        mock_neon_client.return_value.search_account_by_email.return_value = [
            {},
            {},
        ]

        # Update the expiration since the fixture has one some time ago.
        up = await sync_to_async(UserProfileWithParentsFactory.create)(
            email_confirmed=False
        )

        r = await self.async_client.post(
            reverse("email_confirm", args=[up.activation_key])
        )
        self.assertEqual(
            200,
            r.status_code,
            msg="Did not get 200 code when activating account. "
            f"Instead got {r.status_code}",
        )

        self.assertIn("[Action Needed]:", mail.outbox[-1].subject)
        self.assertIn(up.user.email, mail.outbox[-1].subject)

        self.assertIn(f"'{up.user.email}'", mail.outbox[-1].body)
        self.assertIn(
            f"https://www.courtlistener.com/admin/auth/user/{up.user.pk}/change/",
            mail.outbox[-1].body,
        )
        self.assertIn(
            "https://support.neonone.com/hc/en-us/articles/4407408776717-Account-Match-Queue",
            mail.outbox[-1].body,
        )

    async def test_can_update_profile_with_neon_data(
        self, mock_neon_client
    ) -> None:
        """Tests whether we can use the existing neon account to set the neon_account_id in the user's profile."""
        # mock the search_account_by_email method to return array with one element
        mock_neon_client.return_value.search_account_by_email.return_value = [
            {"Account ID": "1256"}
        ]

        # Update the expiration since the fixture has one some time ago.
        up = await sync_to_async(UserProfileWithParentsFactory.create)(
            email_confirmed=False
        )

        r = await self.async_client.post(
            reverse("email_confirm", args=[up.activation_key])
        )
        self.assertEqual(
            200,
            r.status_code,
            msg="Did not get 200 code when activating account. "
            f"Instead got {r.status_code}",
        )

        await up.arefresh_from_db()
        self.assertEqual(up.neon_account_id, "1256")

    async def test_can_create_neon_account(self, mock_neon_client) -> None:
        """Tests whether we can create a new neon account after we confirm the email address."""
        # mock the search_account_by_email method to return am empty array
        mock_neon_client.return_value.search_account_by_email.return_value = []

        # mock the method to create a new user
        mock_neon_client.return_value.create_account.return_value = 9876

        # Update the expiration since the fixture has one some time ago.
        up = await sync_to_async(UserProfileWithParentsFactory.create)(
            email_confirmed=False
        )

        r = await self.async_client.post(
            reverse("email_confirm", args=[up.activation_key])
        )
        self.assertEqual(
            200,
            r.status_code,
            msg="Did not get 200 code when activating account. "
            f"Instead got {r.status_code}",
        )

        await up.arefresh_from_db()
        self.assertEqual(up.neon_account_id, "9876")


@override_settings(DEVELOPMENT=False)
@patch("cl.users.views.create_neon_account")
@patch("cl.users.views.update_neon_account")
class NeonAccountUpdateTest(TestCase):
    def setUp(self) -> None:
        self.client = AsyncClient()
        self.up = UserProfileWithParentsFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
        )

    async def test_can_call_update_task_when_account_id_found(
        self, update_account_mock, create_account_mock
    ) -> None:
        """Tests whether we use the update task when the account has a neon_account_id."""
        self.up.neon_account_id = "12345"
        await self.up.asave()

        await self.client.alogin(username="pandora", password="password")
        r = await self.client.post(
            reverse("view_settings"),
            {
                "first_name": "test_name",
                "last_name": "test_last_name",
                "email": self.up.user.email,
            },
            follow=True,
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        update_account_mock.delay.assert_called_once_with(self.up.user.pk)
        create_account_mock.delay.assert_not_called()

    async def test_can_call_create_task_when_no_account_id_found(
        self, update_account_mock, create_account_mock
    ) -> None:
        """Tests whether we use the create task when the account does not have a neon_account_id."""
        await self.client.alogin(username="pandora", password="password")
        r = await self.client.post(
            reverse("view_settings"),
            {
                "first_name": "test_name",
                "last_name": "test_last_name",
                "email": self.up.user.email,
            },
            follow=True,
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        create_account_mock.delay.assert_called_once_with(self.up.user.pk)
        update_account_mock.delay.assert_not_called()


@patch("cl.users.views.create_neon_account")
@patch("cl.users.views.update_neon_account")
class SaveQueryHistorySettingTest(TestCase):
    """Can users change whether their search queries are saved?"""

    def test_can_disable_save_query_history(
        self, update_account_mock, create_account_mock
    ) -> None:
        """Does unchecking the box on the settings page disable it?"""
        up = UserProfileWithParentsFactory.create()
        self.assertTrue(up.save_query_history)
        self.client.force_login(up.user)
        r = self.client.post(
            reverse("view_settings"),
            {
                "first_name": "test_name",
                "last_name": "test_last_name",
                "email": up.user.email,
            },
            follow=True,
        )

        self.assertEqual(r.status_code, HTTPStatus.OK)
        up.refresh_from_db()
        self.assertFalse(up.save_query_history)


@patch("cl.users.views.OptInConsentForm.is_valid", new=lambda self: True)
@patch(
    "cl.custom_filters.decorators.verify_honeypot_value",
    new=lambda request, field_name: None,
)
class RegisterViewTest(TestCase):
    async def test_register_with_valid_ascii_username(self) -> None:
        """Register a user with a valid username."""
        data = {
            "username": "admin1",
            "email": "admin1@example.com",
            "first_name": "User",
            "last_name": "Admin",
            "password1": "TestPassw0rd!",
            "password2": "TestPassw0rd!",
            "consent": True,
        }

        response = await self.async_client.post(
            reverse("register"), data, follow=True
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertTrue(await User.objects.filter(username="admin1").aexists())

    async def test_register_rejects_homoglyph_username(self) -> None:
        """Register a user with an invalid username containing a homoglyph.

        It must be rejected:
        """
        invalid_username = "adm" + "\u0456" + "n2"
        data = {
            "username": invalid_username,
            "email": "admin2@example.com",
            "first_name": "User",
            "last_name": "Admin",
            "password1": "TestPassw0rd!",
            "password2": "TestPassw0rd!",
            "consent": True,
        }

        response = await self.async_client.post(
            reverse("register"), data, follow=True
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # The user must not be registered.
        self.assertFalse(
            await User.objects.filter(username=invalid_username).aexists()
        )

        form = response.context.get("form")
        self.assertIsNotNone(form, "Expected 'form' in template context")
        # The username field should display an error.
        self.assertIn("username", form.errors)

    async def test_failed_profile_save_does_not_leave_user(self) -> None:
        """A failed profile save must not leave a user behind.

        A user without a profile can't log in.
        """
        data = {
            "username": "admin3",
            "email": "admin3@example.com",
            "first_name": "User",
            "last_name": "Admin",
            "password1": "TestPassw0rd!",
            "password2": "TestPassw0rd!",
            "consent": True,
        }

        with patch.object(
            UserProfile, "save", side_effect=IntegrityError("profile")
        ):
            response = await self.async_client.post(
                reverse("register"), data, follow=True
            )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertFalse(
            await User.objects.filter(username="admin3").aexists()
        )

        form = response.context.get("form")
        self.assertIsNotNone(form, "Expected 'form' in template context")
        self.assertIn("username", form.errors)

    def test_generate_activation_key_is_not_brute_forceable(self) -> None:
        """Is the activation key a high-entropy CSPRNG token?

        Regression test for GHSA-638g-xf9h-6qcg: the old sha1_activation_key()
        derived its output from a 20-bit salt plus attacker-known input
        (username/email), collapsing to a brute-forceable ~1M-value keyspace.

        Our current key has 2^160 possible values while the old had 2^20. The
        old token would have a 37% chance of collision within 1000 random
        tokens. The high-entropy version has a 1 in 3×10^42 probability. ∴ a
        collision within this test indicates a regression to a low
        entropy generation scheme.
        """
        keys = {generate_activation_key() for _ in range(1000)}
        self.assertEqual(len(keys), 1000, "Generated keys were not unique")

    async def test_claiming_a_stub_account_issues_a_fresh_unguessable_key(
        self,
    ) -> None:
        """Claiming a donor stub account via register() must update the activation key. See GHSA-638g-xf9h-6qcg."""
        _, stub_profile = await sync_to_async(create_stub_account)(
            {
                "email": "donor@example.com",
                "first_name": "Donor",
                "last_name": "Person",
            },
            {
                "address1": "123 Main St",
                "address2": "",
                "city": "Anytown",
                "state": "XX",
                "zip_code": "00000",
            },
        )
        old_key = stub_profile.activation_key

        data = {
            "username": "attacker",
            "email": "donor@example.com",
            "first_name": "Attacker",
            "last_name": "Person",
            "password1": "TestPassw0rd!",
            "password2": "TestPassw0rd!",
            "consent": True,
        }
        response = await self.async_client.post(
            reverse("register"), data, follow=True
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        await stub_profile.arefresh_from_db()
        self.assertNotEqual(stub_profile.activation_key, old_key)
        self.assertIsNotNone(
            re.fullmatch(r"[0-9a-f]{40}", stub_profile.activation_key),
            f"{stub_profile.activation_key} is not a 40-char lowercase hex "
            "string",
        )

    @staticmethod
    def registration_data(username: str, email: str) -> dict[str, str | bool]:
        """Build a valid registration POST for the given username and email."""
        return {
            "username": username,
            "email": email,
            "first_name": "User",
            "last_name": "Person",
            "password1": "TestPassw0rd!",
            "password2": "TestPassw0rd!",
            "consent": True,
        }

    @staticmethod
    def normalize_page(content: bytes) -> bytes:
        """Mask the parts of a rendered page that legitimately differ between two otherwise identical responses: the per-response CSP nonce and the analytics snippet that base.html includes at random one time in ten. Whitespace is collapsed because that snippet's template block leaves different whitespace behind depending on whether it rendered."""
        content = re.sub(rb'nonce="[^"]*"', b'nonce=""', content)
        content = re.sub(
            rb"<script\s+defer\s+data-domain=.*?</script>",
            b"",
            content,
            flags=re.DOTALL,
        )
        return re.sub(rb"\s+", b" ", content)

    async def test_taken_email_is_indistinguishable_from_a_fresh_signup(
        self,
    ) -> None:
        """Registering with an address that already has an account must return exactly what a successful registration returns, create no account, and tell only the address owner by email.

        See issue #7854. "This email is already in use" would let anyone test
        whether an address has a CourtListener account.
        """
        email = "shared@example.com"
        fresh = await self.async_client.post(
            reverse("register"),
            self.registration_data("first_signup", email),
            follow=True,
        )
        self.assertEqual(fresh.status_code, HTTPStatus.OK)
        mail.outbox.clear()

        duplicate = await self.async_client.post(
            reverse("register"),
            self.registration_data("second_signup", email),
            follow=True,
        )

        self.assertEqual(duplicate.status_code, fresh.status_code)
        self.assertEqual(duplicate.redirect_chain, fresh.redirect_chain)
        self.assertEqual(
            self.normalize_page(duplicate.content),
            self.normalize_page(fresh.content),
        )

        # No second account, and the first one is untouched.
        self.assertFalse(
            await User.objects.filter(username="second_signup").aexists()
        )
        self.assertEqual(
            await User.objects.filter(email__iexact=email).acount(), 1
        )

        # The address owner, and nobody else, hears about the attempt.
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [email])
        self.assertIn("already exists", message.body)
        self.assertIn(reverse("sign-in"), message.body)
        self.assertIn(reverse("password_reset"), message.body)

    async def test_email_uniqueness_check_folds_case(self) -> None:
        """Addresses that differ only in case are the same address."""
        await sync_to_async(UserProfileWithParentsFactory.create)(
            user__email="Casey@Example.com"
        )
        mail.outbox.clear()

        response = await self.async_client.post(
            reverse("register"),
            self.registration_data("casey2", "casey@example.COM"),
            follow=True,
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertFalse(
            await User.objects.filter(username="casey2").aexists()
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["casey@example.COM"])

    async def test_email_shaped_usernames_are_rejected_regardless(
        self,
    ) -> None:
        """A username shaped like an email address is refused with the same format error whether or not it matches an existing account's email.

        Refusing only the addresses that have accounts, however the error is
        worded, would tell the registrant that the address has an account.
        """
        await sync_to_async(UserProfileWithParentsFactory.create)(
            user__username="ada", user__email="ada@example.com"
        )

        errors_seen = []
        for username in [
            "ada@example.com",  # Another account's address
            "Ada@Example.com",  # Same, different case
            "nobody@example.com",  # An address with no account
            "mal@or.y",  # Email-shaped, though nobody's address
        ]:
            with self.subTest(username=username):
                response = await self.async_client.post(
                    reverse("register"),
                    self.registration_data(username, "mallory@example.com"),
                )
                self.assertEqual(response.status_code, HTTPStatus.OK)
                username_errors = response.context["form"].errors["username"]
                self.assertEqual(len(username_errors), 1)
                self.assertNotIn("exists", username_errors[0].lower())
                self.assertNotIn("taken", username_errors[0].lower())
                errors_seen.append(tuple(username_errors))
                self.assertFalse(
                    await User.objects.filter(
                        username__iexact=username
                    ).aexists()
                )

        # Every attempt got exactly the same error.
        self.assertEqual(len(set(errors_seen)), 1)

    async def test_an_at_sign_alone_does_not_make_a_username_an_email(
        self,
    ) -> None:
        """A username with an "@" but no domain is not email-shaped and is still allowed."""
        response = await self.async_client.post(
            reverse("register"),
            self.registration_data("mal@ory", "mallory@example.com"),
            follow=True,
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertTrue(
            await User.objects.filter(username="mal@ory").aexists()
        )

    async def test_refused_duplicate_still_hashes_a_password(self) -> None:
        """The refused path must pay for a password hash like the real signup does, or response time alone would tell an observer which path ran."""
        await sync_to_async(UserProfileWithParentsFactory.create)(
            user__email="taken@example.com"
        )
        with patch.object(User, "set_password") as set_password_mock:
            await self.async_client.post(
                reverse("register"),
                self.registration_data("latecomer", "taken@example.com"),
            )
        set_password_mock.assert_called_once_with("TestPassw0rd!")
        self.assertFalse(
            await User.objects.filter(username="latecomer").aexists()
        )

    async def test_stub_lookup_ignores_surrounding_whitespace(self) -> None:
        """An address with stray whitespace must still find the stub account, or the form's stripped-address duplicate check would see that stub as somebody else's account and refuse the claim."""
        stub_user, _ = await sync_to_async(create_stub_account)(
            {
                "email": "donor@example.com",
                "first_name": "Donor",
                "last_name": "Person",
            },
            {
                "address1": "123 Main St",
                "address2": "",
                "city": "Anytown",
                "state": "XX",
                "zip_code": "00000",
            },
        )

        response = await self.async_client.post(
            reverse("register"),
            self.registration_data("donor", "  donor@example.com  "),
            follow=True,
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        await stub_user.arefresh_from_db()
        self.assertEqual(stub_user.username, "donor")
        self.assertEqual(
            await User.objects.filter(email="donor@example.com").acount(), 1
        )

    def test_claims_the_most_recent_of_several_stubs(self) -> None:
        """When more than one stub holds the address, does registering claim the most recent one and leave the others alone, rather than failing or treating the address as taken?"""
        email = "donor@example.com"
        older, newer = (
            UserProfileWithParentsFactory(
                stub_account=True,
                user__email=email,
                user__is_active=False,
                user__date_joined=datetime(year, 1, 1, tzinfo=UTC),
            )
            for year in (2020, 2024)
        )

        response = self.client.post(
            reverse("register"),
            self.registration_data("donor", email),
            follow=True,
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        newer.refresh_from_db()
        self.assertEqual(newer.user.username, "donor")
        self.assertTrue(newer.user.is_active)
        self.assertFalse(newer.stub_account)
        older.refresh_from_db()
        self.assertTrue(older.stub_account)
        self.assertFalse(older.user.is_active)

    def test_claims_a_donor_stub_over_a_newer_deleted_account(self) -> None:
        """When a donor's stub and a newer deleted account share the address, does registering claim the donor's active stub, so their membership comes with the account?"""
        email = "donor@example.com"
        donor = UserProfileWithParentsFactory(
            stub_account=True,
            user__email=email,
            user__is_active=True,
            user__date_joined=datetime(2020, 1, 1, tzinfo=UTC),
        )
        deleted = UserProfileWithParentsFactory(
            stub_account=True,
            user__email=email,
            user__is_active=False,
            user__date_joined=datetime(2024, 1, 1, tzinfo=UTC),
        )

        response = self.client.post(
            reverse("register"),
            self.registration_data("donor", email),
            follow=True,
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        donor.refresh_from_db()
        self.assertEqual(donor.user.username, "donor")
        self.assertFalse(donor.stub_account)
        deleted.refresh_from_db()
        self.assertTrue(deleted.stub_account)
        self.assertFalse(deleted.user.is_active)

    async def test_stub_account_claim_is_not_treated_as_a_duplicate(
        self,
    ) -> None:
        """Claiming a donor stub account binds the form to the account that already holds the address, so it must upgrade the stub rather than be refused as a duplicate."""
        stub_user, _ = await sync_to_async(create_stub_account)(
            {
                "email": "donor@example.com",
                "first_name": "Donor",
                "last_name": "Person",
            },
            {
                "address1": "123 Main St",
                "address2": "",
                "city": "Anytown",
                "state": "XX",
                "zip_code": "00000",
            },
        )
        mail.outbox.clear()

        response = await self.async_client.post(
            reverse("register"),
            self.registration_data("donor", "donor@example.com"),
            follow=True,
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)

        stub_user = await User.objects.select_related("profile").aget(
            pk=stub_user.pk
        )
        self.assertEqual(stub_user.username, "donor")
        self.assertTrue(stub_user.is_active)
        self.assertFalse(stub_user.profile.stub_account)
        self.assertEqual(
            await User.objects.filter(email="donor@example.com").acount(), 1
        )

        # The claimant gets the activation email, not the "already exists" one.
        recipients = [m.to for m in mail.outbox]
        self.assertIn(["donor@example.com"], recipients)
        subjects = [m.subject for m in mail.outbox]
        self.assertIn(
            "Confirm your account on CourtListener.com",
            subjects,
        )
        self.assertNotIn(
            "You already have an account on CourtListener.com",
            subjects,
        )

    @patch("cl.users.views.notify_existing_account_holder")
    @patch("cl.users.views.send_new_account_emails")
    async def test_both_outcomes_enqueue_mail_instead_of_sending_it(
        self, new_account_mock: MagicMock, existing_account_mock: MagicMock
    ) -> None:
        """Neither outcome may send mail synchronously in the view.

        A fresh signup that sent two emails inline while a refused duplicate
        sent one would be distinguishable by response time alone.
        """
        email = "timing@example.com"
        mail.outbox.clear()

        await self.async_client.post(
            reverse("register"),
            self.registration_data("timing_first", email),
        )
        user = await User.objects.aget(username="timing_first")
        new_account_mock.delay.assert_called_once_with(user.pk)
        existing_account_mock.delay.assert_not_called()
        self.assertEqual(mail.outbox, [])

        await self.async_client.post(
            reverse("register"),
            self.registration_data("timing_second", email),
        )
        existing_account_mock.delay.assert_called_once_with(email)
        new_account_mock.delay.assert_called_once()
        self.assertEqual(mail.outbox, [])


class DuplicateEmailSettingsTest(TestCase):
    """Users who already hold an address on more than one account exist and must keep working until those duplicates are cleaned up."""

    def setUp(self) -> None:
        self.client = AsyncClient()
        self.email = "twice@example.com"
        UserProfileWithParentsFactory.create(
            user__username="other_holder", user__email=self.email
        )
        self.up = UserProfileWithParentsFactory.create(
            user__username="pandora",
            user__password=make_password("password"),
            user__email=self.email,
        )

    async def test_existing_duplicate_can_still_save_settings(self) -> None:
        """Regression test: the registration form's uniqueness check must not leak into UserForm, or a user whose address is shared with another account could never save their settings page. See issue #7854."""
        self.assertTrue(
            await self.client.alogin(username="pandora", password="password")
        )
        response = await self.client.post(
            reverse("view_settings"),
            {
                "first_name": "Still",
                "last_name": "Works",
                "email": self.email,
            },
            follow=True,
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn(
            message_dict["settings_changed_successfully"]["message"],
            response.content.decode(),
        )
        await self.up.user.arefresh_from_db()
        self.assertEqual(self.up.user.first_name, "Still")
        self.assertEqual(self.up.user.email, self.email)


class UserAdminEmailSearchTest(TestCase):
    """Admin user search uses the LOWER(email) index for complete addresses."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory.create(
            username="admin-search",
            first_name="Ada",
            last_name="Lovelace",
            email="Matcher@Example.com",
        )
        cls.other = UserFactory.create(
            username="other-user",
            first_name="Other",
            last_name="Person",
            email="other@example.org",
        )

    def setUp(self) -> None:
        self.user_admin = UserAdmin(model=User, admin_site=admin.site)
        self.request = RequestFactory().get(
            reverse("admin:auth_user_changelist")
        )

    def search(self, term: str) -> QuerySet[User]:
        """Run the User admin changelist search and return the queryset."""
        results, _use_distinct = self.user_admin.get_search_results(
            self.request, User.objects.all(), term
        )
        return results

    def test_email_search_finds_the_account_regardless_of_case(self) -> None:
        """Does a differently-cased complete address still find the account?"""
        for email in [
            "Matcher@Example.com",
            "matcher@example.com",
            "MATCHER@EXAMPLE.COM",
        ]:
            with self.subTest(email=email):
                self.assertEqual(
                    list(
                        self.search(email).values_list("username", flat=True)
                    ),
                    ["admin-search"],
                )

    def test_a_different_address_does_not_match(self) -> None:
        """Is a complete address match exact, once case is set aside?"""
        self.assertEqual(
            list(
                self.search("nobody@example.com").values_list("pk", flat=True)
            ),
            [],
        )

    def test_partial_email_search_still_matches(self) -> None:
        """Do domain and partial-address terms still use substring search?"""
        cases = (
            ("@example.com", "admin-search"),
            ("Matcher@", "admin-search"),
            ("@example.org", "other-user"),
        )
        for term, username in cases:
            with self.subTest(term=term):
                self.assertEqual(
                    list(self.search(term).values_list("username", flat=True)),
                    [username],
                )

    def test_email_search_folds_case_in_sql(self) -> None:
        """Does a complete address compile to LOWER() rather than UPPER()/LIKE?"""
        sql = str(self.search("matcher@example.com").query)
        self.assertIn("LOWER", sql.upper())
        self.assertNotIn("UPPER", sql.upper())
        self.assertNotIn("LIKE", sql.upper())

    def test_username_search_still_works(self) -> None:
        """Does a non-address term still search username and name?"""
        self.assertEqual(
            list(
                self.search("admin-search").values_list("username", flat=True)
            ),
            ["admin-search"],
        )
        self.assertEqual(
            list(self.search("Lovelace").values_list("username", flat=True)),
            ["admin-search"],
        )

    def test_empty_search_returns_everyone(self) -> None:
        """Does an empty term leave the queryset unfiltered?"""
        results, use_distinct = self.user_admin.get_search_results(
            self.request, User.objects.all(), ""
        )
        self.assertEqual(results.count(), User.objects.count())
        self.assertFalse(use_distinct)


class UserAdminNeonLinksTest(TestCase):
    """Tests for the Neon links shown on the user admin page."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create(
            neon_account_id="112684"
        ).user

    def test_no_links_without_neon_ids(self) -> None:
        """Users with no Neon account or membership get no Neon links."""
        user = UserProfileWithParentsFactory.create().user
        self.assertEqual(UserAdmin._get_neon_links(user.pk), [])

    def test_account_link(self) -> None:
        """A Neon account ID produces a link to the Neon account page."""
        self.assertEqual(
            UserAdmin._get_neon_links(self.user.pk),
            [
                {
                    "href": "https://donate.free.law/admin/accounts/112684/about",
                    "label": "Neon User",
                }
            ],
        )

    def test_account_and_membership_links(self) -> None:
        """A membership with a Neon ID adds a link to the membership page."""
        NeonMembershipFactory(user=self.user, neon_id="11394")
        self.assertEqual(
            [link["href"] for link in UserAdmin._get_neon_links(self.user.pk)],
            [
                "https://donate.free.law/admin/accounts/112684/about",
                "https://donate.free.law/admin/memberships/11394",
            ],
        )


class UserAdminMembershipLinksTest(TestCase):
    """Tests for the links to the standalone membership and throttle admins."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a user without a membership."""
        cls.user = UserProfileWithParentsFactory.create().user

    def test_links_without_membership(self) -> None:
        """Users with no membership get a link to add one for them."""
        self.assertEqual(
            UserAdmin._get_membership_admin_links(self.user.pk),
            [
                {
                    "href": f"{reverse('admin:donate_neonmembership_add')}?user={self.user.pk}",
                    "label": "Add Membership",
                },
                {
                    "href": f"{reverse('admin:api_apithrottle_changelist')}?user={self.user.pk}",
                    "label": "API Throttles",
                },
            ],
        )

    def test_links_with_membership(self) -> None:
        """Users with a membership get a link to edit it."""
        membership = NeonMembershipFactory(user=self.user)
        links = UserAdmin._get_membership_admin_links(self.user.pk)
        self.assertEqual(
            links[0],
            {
                "href": reverse(
                    "admin:donate_neonmembership_change",
                    args=[membership.pk],
                ),
                "label": "Edit Membership",
            },
        )


class UserAdminApiCallsCountTest(TestCase):
    """Tests for UserAdmin.api_calls_count.

    Fixes COURTLISTENER-C5S: DataError when visiting /admin/auth/user/add/
    because obj.id is None for unsaved users.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create().user

    def setUp(self) -> None:
        self.user_admin = UserAdmin(model=User, admin_site=admin.site)

    def test_api_calls_count_returns_zero_for_unsaved_user(self) -> None:
        """api_calls_count should return 0 when obj.id is None."""
        unsaved_user = User()
        result = self.user_admin.api_calls_count(unsaved_user)
        self.assertEqual(result, 0)

    @patch("cl.users.models.get_redis_interface")
    def test_api_calls_count_sums_v3_and_v4(
        self, mock_get_redis: MagicMock
    ) -> None:
        """api_calls_count should sum scores from both v3 and v4 keys."""
        mock_pipe = MagicMock()
        mock_pipe.execute.return_value = [5.0, 10.0]
        mock_redis = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_get_redis.return_value = mock_redis
        result = self.user_admin.api_calls_count(self.user)
        self.assertEqual(result, 15)

    @patch("cl.users.models.get_redis_interface")
    def test_api_calls_count_handles_no_redis_data(
        self, mock_get_redis: MagicMock
    ) -> None:
        """api_calls_count should return 0 when Redis has no data."""
        mock_pipe = MagicMock()
        mock_pipe.execute.return_value = [None, None]
        mock_redis = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_get_redis.return_value = mock_redis
        result = self.user_admin.api_calls_count(self.user)
        self.assertEqual(result, 0)


class UserProfileAdminActivationKeyTest(TestCase):
    """Tests that the admin can save a profile with a spent activation key.

    Regression test for #7831: confirm_email() blanks activation_key once it
    has been used (GHSA-638g-xf9h-6qcg), but the field was required, so the
    User admin page could not be saved for any confirmed account.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.profile = UserProfileWithParentsFactory.create()

    def test_blank_activation_key_passes_model_validation(self) -> None:
        """Does a spent (blank) activation key survive full_clean()?"""
        self.profile.activation_key = ""
        # Raises ValidationError, failing the test, if the field is required.
        self.profile.full_clean()

    def test_admin_inline_does_not_require_an_activation_key(self) -> None:
        """Is activation_key optional on the User admin's profile inline?"""
        request = RequestFactory().get("/")
        request.user = self.profile.user
        formset = UserProfileInline(User, admin.site).get_formset(request)
        self.assertFalse(formset.form.base_fields["activation_key"].required)


class UserProfileTotalApiUsageTest(TestCase):
    """Tests for UserProfile.total_api_usage."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create().user

    @patch("cl.users.models.get_redis_interface")
    def test_sums_v3_and_v4_counts(self, mock_get_redis: MagicMock) -> None:
        """Lifetime total combines v3 and v4 ZSCORE values."""
        mock_pipe = MagicMock()
        mock_pipe.execute.return_value = [5.0, 10.0]

        mock_redis = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe

        mock_get_redis.return_value = mock_redis

        self.assertEqual(self.user.profile.total_api_usage, 15)

    @patch("cl.users.models.get_redis_interface")
    def test_returns_zero_when_no_redis_data(
        self, mock_get_redis: MagicMock
    ) -> None:
        """No Redis entries means a zero total, not a crash."""
        mock_pipe = MagicMock()
        mock_pipe.execute.return_value = [None, None]

        mock_redis = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe

        mock_get_redis.return_value = mock_redis

        self.assertEqual(self.user.profile.total_api_usage, 0)


class ViewApiUsageTest(TestCase):
    """Tests for /profile/api-usage/."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # get_all_throttle_overrides() gets its own @tiered_cache namespace
        # so that parallel test don't clobber each other.
        patcher = mock.patch(
            "cl.lib.decorators.get_tiered_cache_prefix",
            new=lambda: "tiered_view_api_usage_test",
        )
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create().user
        cls.user.set_password("password")
        cls.user.save()
        cls.url = reverse("view_api_usage")

    def setUp(self) -> None:
        clear_tiered_cache()
        self.client.login(username=self.user.username, password="password")

    def tearDown(self) -> None:
        clear_tiered_cache()

    def test_shows_default_throttle_rates(self) -> None:
        """Without overrides, access level falls back to settings defaults."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, "Your Access Level")
        # Default rate exposed in DEFAULT_THROTTLE_RATES["user"].
        self.assertContains(response, "per day")

    def test_shows_override_rates(self) -> None:
        """User APIThrottle overrides replace the defaults in the listing."""
        APIThrottleFactory(
            user=self.user,
            throttle_type=ThrottleType.API,
            rate="10/min",
        )
        APIThrottleFactory(
            user=self.user,
            throttle_type=ThrottleType.API,
            rate="500/day",
        )
        response = self.client.get(self.url)
        self.assertContains(response, "per minute")
        self.assertContains(response, "per day")
        # Default "per hour" rate should NOT appear — overrides replace it.
        self.assertNotContains(response, "per hour")

    def test_blocked_user_filters_zero_rates(self) -> None:
        """A 0/min row is dropped — we don't advertise blocked as a limit."""
        APIThrottleFactory(
            user=self.user,
            throttle_type=ThrottleType.API,
            rate="0/min",
        )
        response = self.client.get(self.url)
        # Heading still renders, but no rate rows for the blocked user.
        self.assertNotContains(response, "per minute")

    @patch("cl.users.models.get_redis_interface")
    def test_total_section_shows_count_and_donate(
        self, mock_get_redis: MagicMock
    ) -> None:
        """Lifetime total renders with a donate link when count > 0."""
        mock_redis = MagicMock()
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        # pipeline.execute() returns results for v3 then v4 zscore calls
        mock_pipe.execute.return_value = [42.0, 0.0]
        mock_get_redis.return_value = mock_redis

        response = self.client.get(self.url)
        self.assertContains(response, "Your Total API Usage")
        self.assertNotContains(response, "No API usage yet")
        self.assertContains(response, "42")
        self.assertContains(response, "donate.free.law/forms/supportflp")

    def test_unauthenticated_redirected(self) -> None:
        """The view is login-required."""
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        self.assertIn("/sign-in/", response["Location"])


@override_settings(WAFFLE_CACHE_PREFIX="ViewApiUsagePromoTest")
class ViewApiUsagePromoTest(TestCase):
    """API-usage page reflects the x2 promo per membership type."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Isolate this class's tiered_cache namespace so cached overrides /
        # exclusion sets don't leak across classes. Start in setUpClass so the
        # patched prefix is active during setUp/tearDown clear_tiered_cache().
        patcher = mock.patch(
            "cl.lib.decorators.get_tiered_cache_prefix",
            new=lambda: "tiered_view_api_usage_promo_test",
        )
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create().user
        cls.user.set_password("password")
        cls.user.save()
        cls.url = reverse("view_api_usage")

    def setUp(self) -> None:
        clear_tiered_cache()
        self.client.login(username=self.user.username, password="password")

    def tearDown(self) -> None:
        clear_tiered_cache()

    def _add_membership(self, level: int, rate: str) -> None:
        """Give the test user an active membership with one MEMBERSHIP rate."""
        NeonMembershipFactory(user=self.user, level=level)
        APIThrottleFactory(
            user=self.user,
            throttle_type=ThrottleType.API,
            rate=rate,
            source=APIThrottle.Source.MEMBERSHIP,
        )

    @override_switch(DOUBLE_API_THROTTLES_SWITCH, active=True)
    def test_non_member_default_doubled(self) -> None:
        """Non-member: the displayed default rate is doubled during the promo."""
        response = self.client.get(self.url)
        # Test settings default is 5000/day; promo shows 10,000.
        self.assertContains(response, "<strong>10,000</strong>")
        self.assertContains(response, "per day")

    @override_switch(DOUBLE_API_THROTTLES_SWITCH, active=False)
    def test_non_member_default_not_doubled_when_off(self) -> None:
        """Non-member: base default rate shown when the promo is off."""
        response = self.client.get(self.url)
        self.assertContains(response, "<strong>5,000</strong>")
        self.assertNotContains(response, "<strong>10,000</strong>")

    @override_switch(DOUBLE_API_THROTTLES_SWITCH, active=True)
    def test_paid_member_doubled(self) -> None:
        """Paid member: 10/min is shown as 20/min during the promo."""
        self._add_membership(NeonMembershipLevel.TIER_2, "10/min")
        response = self.client.get(self.url)
        self.assertContains(response, "<strong>20</strong>")
        self.assertContains(response, "per minute")
        self.assertNotContains(response, "<strong>10</strong>")

    @override_switch(DOUBLE_API_THROTTLES_SWITCH, active=True)
    def test_lso_member_doubled(self) -> None:
        """LSO member: 10/min is shown as 20/min during the promo."""
        self._add_membership(NeonMembershipLevel.LSO_1, "10/min")
        response = self.client.get(self.url)
        self.assertContains(response, "<strong>20</strong>")
        self.assertContains(response, "per minute")
        self.assertNotContains(response, "<strong>10</strong>")

    @override_switch(DOUBLE_API_THROTTLES_SWITCH, active=True)
    def test_edu_member_not_doubled(self) -> None:
        """EDU member: rate shown unchanged during the promo."""
        self._add_membership(NeonMembershipLevel.EDU, "20/hour")
        response = self.client.get(self.url)
        self.assertContains(response, "<strong>20</strong>")
        self.assertContains(response, "per hour")
        self.assertNotContains(response, "<strong>40</strong>")


class TagZohoRecordForMembershipTest(TestCase):
    """Tests for the tag_zoho_record_for_membership Celery task."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserFactory.create()

    @patch("cl.users.tasks.ContactsModule")
    @patch("cl.users.tasks.LeadsModule")
    def test_tags_lead_when_lead_match_found(
        self, mock_leads_class, mock_contacts_class
    ) -> None:
        """Tags the Lead when a Lead match is found by CL ID/email."""
        mock_lead = MagicMock()
        mock_lead.get_id.return_value = 42
        mock_leads = mock_leads_class.return_value
        mock_leads.get_record_by_cl_id_or_email.return_value = [mock_lead]
        mock_contacts = mock_contacts_class.return_value

        tag_zoho_record_for_membership.delay(
            self.user.pk, NeonMembershipLevel.TIER_1
        )

        mock_leads.add_tags.assert_called_once_with(42, ["CL Membership"])
        mock_contacts.add_tags.assert_not_called()

    @patch("cl.users.tasks.ContactsModule")
    @patch("cl.users.tasks.LeadsModule")
    def test_tags_contact_when_only_contact_match_found(
        self, mock_leads_class, mock_contacts_class
    ) -> None:
        """Falls back to the Contact module when no Lead match is found."""
        mock_leads = mock_leads_class.return_value
        mock_leads.get_record_by_cl_id_or_email.return_value = []
        mock_contact = MagicMock()
        mock_contact.get_id.return_value = 99
        mock_contacts = mock_contacts_class.return_value
        mock_contacts.get_record_by_cl_id_or_email.return_value = [
            mock_contact
        ]

        tag_zoho_record_for_membership.delay(
            self.user.pk, NeonMembershipLevel.EDU
        )

        mock_leads.add_tags.assert_not_called()
        mock_contacts.add_tags.assert_called_once_with(99, ["Student"])

    @patch("cl.users.tasks.ContactsModule")
    @patch("cl.users.tasks.LeadsModule")
    def test_no_op_when_no_record_found(
        self, mock_leads_class, mock_contacts_class
    ) -> None:
        """Skips tagging when neither a Lead nor Contact match exists."""
        mock_leads = mock_leads_class.return_value
        mock_leads.get_record_by_cl_id_or_email.return_value = []
        mock_contacts = mock_contacts_class.return_value
        mock_contacts.get_record_by_cl_id_or_email.return_value = []

        tag_zoho_record_for_membership.delay(
            self.user.pk, NeonMembershipLevel.TIER_1
        )

        mock_leads.add_tags.assert_not_called()
        mock_contacts.add_tags.assert_not_called()


class TagZohoRecordTest(SimpleTestCase):
    """Tests for the tag_zoho_record Celery task (chained, no search)."""

    @patch("cl.users.tasks.ContactsModule")
    @patch("cl.users.tasks.LeadsModule")
    def test_tags_lead_when_record_info_points_to_lead(
        self, mock_leads_class, mock_contacts_class
    ) -> None:
        """Tags the Lead directly using the record id from the chain."""
        mock_leads = mock_leads_class.return_value
        mock_contacts = mock_contacts_class.return_value

        tag_zoho_record.delay(("Leads", 42), NeonMembershipLevel.TIER_1)

        mock_leads.add_tags.assert_called_once_with(42, ["CL Membership"])
        mock_contacts.add_tags.assert_not_called()

    @patch("cl.users.tasks.ContactsModule")
    @patch("cl.users.tasks.LeadsModule")
    def test_tags_contact_when_record_info_points_to_contact(
        self, mock_leads_class, mock_contacts_class
    ) -> None:
        """Tags the Contact directly using the record id from the chain."""
        mock_leads = mock_leads_class.return_value
        mock_contacts = mock_contacts_class.return_value

        tag_zoho_record.delay(("Contacts", 99), NeonMembershipLevel.EDU)

        mock_leads.add_tags.assert_not_called()
        mock_contacts.add_tags.assert_called_once_with(99, ["Student"])

    @patch("cl.users.tasks.ContactsModule")
    @patch("cl.users.tasks.LeadsModule")
    def test_no_op_when_record_info_is_none(
        self, mock_leads_class, mock_contacts_class
    ) -> None:
        """Skips tagging when the upstream task returned no record."""
        mock_leads = mock_leads_class.return_value
        mock_contacts = mock_contacts_class.return_value

        tag_zoho_record.delay(None, NeonMembershipLevel.TIER_1)

        mock_leads.add_tags.assert_not_called()
        mock_contacts.add_tags.assert_not_called()


class RefreshAPIThrottlesAdminTest(TestCase):
    def setUp(self):
        self.staff = UserFactory(is_staff=True, is_superuser=True)
        self.target = UserProfileWithParentsFactory().user
        self.client = Client()
        self.client.force_login(self.staff)
        self.changelist_url = reverse("admin:auth_user_changelist")

    def _run_action(self, *user_pks):
        return self.client.post(
            self.changelist_url,
            {
                "action": "refresh_api_throttles",
                "_selected_action": [str(pk) for pk in user_pks],
            },
            follow=True,
        )

    def test_action_refreshes_throttles_for_active_member(self):
        """The action installs Tier 1 rates for an active Tier 1 member."""
        NeonMembership.objects.create(
            user=self.target,
            neon_id="t1",
            level=NeonMembershipLevel.TIER_1,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
            termination_date=now().date() + timedelta(days=30),
        )

        self._run_action(self.target.pk)

        rates = sorted(
            APIThrottle.objects.filter(
                user=self.target,
                source=APIThrottle.Source.MEMBERSHIP,
            ).values_list("rate", flat=True)
        )
        self.assertEqual(rates, sorted(["10/min", "75/hour", "300/day"]))

    def test_action_skips_user_without_active_membership(self):
        """Users with no active membership are skipped with a warning."""
        r = self._run_action(self.target.pk)
        msgs = [m.message for m in r.context["messages"]]
        self.assertTrue(any("no active Neon membership" in m for m in msgs))
        self.assertFalse(APIThrottle.objects.filter(user=self.target).exists())

    def test_action_warns_when_level_has_no_mapping(self):
        """An active membership whose level isn't in LEVEL_TO_RATES is reported."""
        # BASIC has no entry in LEVEL_TO_RATES, so apply_membership_throttles
        # returns False even though the membership is active.
        NeonMembership.objects.create(
            user=self.target,
            neon_id="basic",
            level=NeonMembershipLevel.BASIC,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
            termination_date=now().date() + timedelta(days=30),
        )

        r = self._run_action(self.target.pk)

        msgs = [m.message for m in r.context["messages"]]
        self.assertTrue(any("no matching membership level" in m for m in msgs))
        # No success message should appear, and no rows should be written.
        self.assertFalse(any("Refreshed API throttles" in m for m in msgs))
        self.assertFalse(APIThrottle.objects.filter(user=self.target).exists())

    def test_action_handles_mixed_queryset(self):
        """Action refreshes active members and skips inactive ones in one run."""
        active = UserProfileWithParentsFactory().user
        NeonMembership.objects.create(
            user=active,
            neon_id="t2",
            level=NeonMembershipLevel.TIER_1,
            payment_status=MembershipPaymentStatus.SUCCEEDED,
            termination_date=now().date() + timedelta(days=30),
        )

        self._run_action(active.pk, self.target.pk)

        # Active user got rates
        self.assertTrue(
            APIThrottle.objects.filter(
                user=active,
                source=APIThrottle.Source.MEMBERSHIP,
            ).exists()
        )
        # Inactive user got nothing
        self.assertFalse(APIThrottle.objects.filter(user=self.target).exists())


class AccountBuildingMixin:
    """Builds accounts for the sign-in and password-reset tests.

    Both need the same thing: an account with a known password whose active,
    confirmed and stub flags can be set per case.
    """

    PASSWORD = "a-good-password"

    def make_user(
        self,
        username: str,
        email: str,
        password: str = PASSWORD,
        last_login: datetime | None = None,
        is_active: bool = True,
        email_confirmed: bool = True,
        stub_account: bool = False,
    ) -> User:
        """Build an account.

        Args:
            username: The account's username.
            email: The account's email address.
            password: The plaintext password to set.
            last_login: When the account last signed in, or None for never.
            is_active: Whether the account is active.
            email_confirmed: Whether its address has been confirmed.
            stub_account: Whether it's a stub, as donations create.

        Returns:
            The new User.
        """
        return UserProfileWithParentsFactory.create(
            user__username=username,
            user__email=email,
            user__password=make_password(password),
            user__is_active=is_active,
            user__last_login=last_login,
            email_confirmed=email_confirmed,
            stub_account=stub_account,
        ).user


class EmailOrUsernameSignInTest(AccountBuildingMixin, TestCase):
    """Tests for signing in with a username or an email address.

    These go through the sign-in view rather than calling the backend, so that
    the form's own checks — the generic error, the "confirm your address"
    message — are part of what's covered.
    """

    def sign_in(self, identifier: str, password: str) -> HttpResponse:
        """POST the sign-in form.

        Args:
            identifier: What to put in the username field.
            password: What to put in the password field.

        Returns:
            The view's response.
        """
        return self.client.post(
            reverse("sign-in"),
            {"username": identifier, "password": password},
        )

    def assert_signed_in_as(self, user: User) -> None:
        """Assert the test client's session belongs to the given account.

        Args:
            user: The account the client should be signed in as.
        """
        self.assertEqual(
            self.client.session.get("_auth_user_id"), str(user.pk)
        )

    def assert_not_signed_in(self) -> None:
        """Assert the test client has no session."""
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_signing_in_with_an_email_address(self) -> None:
        """Can somebody who only remembers their address sign in with it?"""
        user = self.make_user("taylor", "Taylor@example.com")

        for identifier in [
            user.email,
            user.email.lower(),
            user.email.upper(),
            user.username,
        ]:
            with self.subTest(identifier=identifier):
                self.client.logout()
                self.sign_in(identifier, self.PASSWORD)
                self.assert_signed_in_as(user)

    def test_the_password_picks_between_duplicate_accounts(self) -> None:
        """When two accounts share an address, does the submitted password decide which one the person reaches?"""
        shared = "both@example.com"
        older = self.make_user(
            "older", shared, "older-password", last_login=now()
        )
        newer = self.make_user(
            "newer", shared, "newer-password", last_login=now()
        )

        for user, password in [
            (older, "older-password"),
            (newer, "newer-password"),
        ]:
            with self.subTest(username=user.username):
                self.client.logout()
                self.sign_in(shared, password)
                self.assert_signed_in_as(user)

    def test_the_most_recently_used_account_wins_a_tie(self) -> None:
        """When two accounts share an address *and* a password, does the one used most recently win?

        That's the account the duplicate-account merge keeps as primary, so a
        person's experience won't change when their accounts are merged.
        """
        shared = "tie@example.com"
        stale = self.make_user(
            "stale", shared, last_login=now() - timedelta(days=365)
        )
        current = self.make_user("current", shared, last_login=now())

        self.sign_in(shared, self.PASSWORD)
        self.assert_signed_in_as(current)
        self.assertNotEqual(
            self.client.session.get("_auth_user_id"), str(stale.pk)
        )

    def test_a_confirmed_account_beats_an_unconfirmed_one(self) -> None:
        """When both a confirmed and an unconfirmed account match, does the confirmed one win, even though it was used less recently?

        The confirmed account signs its owner in; the unconfirmed one can only
        tell them to go confirm their address. Prefer the one that works.
        """
        shared = "mixed@example.com"
        self.make_user(
            "unconfirmed",
            shared,
            last_login=now(),
            email_confirmed=False,
        )
        confirmed = self.make_user(
            "confirmed",
            shared,
            last_login=now() - timedelta(days=365),
        )

        self.sign_in(shared, self.PASSWORD)
        self.assert_signed_in_as(confirmed)

    def test_an_unconfirmed_account_is_told_to_confirm(self) -> None:
        """Does an unconfirmed account with the right password still get the "validate your email address" message rather than a generic error?"""
        user = self.make_user(
            "unconfirmed", "unconfirmed@example.com", email_confirmed=False
        )

        response = self.sign_in(user.email, self.PASSWORD)
        self.assert_not_signed_in()
        self.assertContains(response, "validate your email address")

    def test_a_shadowing_username_cannot_reach_the_address_owner(self) -> None:
        """Can somebody who registers a username equal to another person's email address get into that person's account?"""
        victim = self.make_user(
            "victim", "victim@example.com", "victim-password"
        )
        self.make_user(
            "victim@example.com", "shadow@example.com", "shadow-password"
        )

        # The shadow's own password reaches the shadow's own account, not the
        # victim's.
        self.sign_in("victim@example.com", "shadow-password")
        self.assertNotEqual(
            self.client.session.get("_auth_user_id"), str(victim.pk)
        )

        # And nothing else gets in without the victim's password.
        self.client.logout()
        self.sign_in("victim@example.com", "a-guess")
        self.assert_not_signed_in()

    def test_a_shadowing_username_cannot_lock_the_owner_out(self) -> None:
        """Does the person whose address was taken as somebody else's username still get to sign in with that address?

        This is the other half of the shadowing problem: without the
        fall-through from a failed username match to the email candidates, the
        shadow would silently lock this person out of email sign-in.
        """
        victim = self.make_user(
            "victim", "victim@example.com", "victim-password"
        )
        self.make_user(
            "victim@example.com", "shadow@example.com", "shadow-password"
        )

        self.sign_in("victim@example.com", "victim-password")
        self.assert_signed_in_as(victim)

    def test_every_failure_gives_the_same_error(self) -> None:
        """Do all the ways of failing look alike, so the form can't be used to find out whether an account exists?"""
        user = self.make_user("taylor", "taylor@example.com")
        self.make_user("shared-one", "shared@example.com")
        self.make_user("shared-two", "shared@example.com")

        attempts = [
            ("an address with no account", "nobody@example.com", "a-guess"),
            ("a username with no account", "nobody", "a-guess"),
            ("a real username, wrong password", user.username, "a-guess"),
            ("a real address, wrong password", user.email, "a-guess"),
            (
                "a shared address, wrong password",
                "shared@example.com",
                "a-guess",
            ),
        ]
        errors = set()
        for description, identifier, password in attempts:
            with self.subTest(description):
                response = self.sign_in(identifier, password)
                self.assert_not_signed_in()
                errors.add(tuple(response.context["form"].non_field_errors()))

        self.assertEqual(len(errors), 1, msg=f"Got varying errors: {errors}")

    def test_only_the_first_few_duplicates_are_checked(self) -> None:
        """Is the candidate loop capped, so that piling accounts onto one address can't turn a single POST into an unbounded number of password hashes?"""
        shared = "crowded@example.com"
        # One more account than the cap allows, each used less recently than
        # the last, so the final one is the one that falls off the end.
        accounts = [
            self.make_user(
                f"crowd-{i}",
                shared,
                f"password-{i}",
                last_login=now() - timedelta(days=i),
            )
            for i in range(MAX_EMAIL_CANDIDATES + 1)
        ]
        beyond_the_cap = accounts[-1]

        self.sign_in(shared, f"password-{MAX_EMAIL_CANDIDATES}")
        self.assert_not_signed_in()

        # The account is fine, it's just past the cap: its username still works.
        self.sign_in(
            beyond_the_cap.username, f"password-{MAX_EMAIL_CANDIDATES}"
        )
        self.assert_signed_in_as(beyond_the_cap)

    def test_planted_accounts_cannot_crowd_out_a_confirmed_one(self) -> None:
        """Can somebody take away a person's email sign-in by pointing enough accounts at their address?

        They must not be able to. Registration doesn't yet refuse a second
        account per address, and changing an address on the settings page
        clears email_confirmed but leaves last_login alone — so without
        confirmed-first ordering, MAX_EMAIL_CANDIDATES freshly-repointed
        accounts would fill the candidate list and push the address's real
        owner out of it.
        """
        shared = "target@example.com"
        owner = self.make_user(
            "owner", shared, last_login=now() - timedelta(days=30)
        )
        # Each of these was confirmed and used on an address its owner did
        # control, then repointed at the victim's — recent last_login, but
        # unconfirmed, because confirming needs the victim's inbox.
        for i in range(MAX_EMAIL_CANDIDATES):
            self.make_user(
                f"planted-{i}",
                shared,
                f"planted-password-{i}",
                last_login=now(),
                email_confirmed=False,
            )

        self.sign_in(shared, self.PASSWORD)
        self.assert_signed_in_as(owner)

    def test_inactive_accounts_are_not_reachable_by_address(self) -> None:
        """Are deactivated accounts kept out of the candidate list?"""
        self.make_user("gone", "gone@example.com", is_active=False)

        self.sign_in("gone@example.com", self.PASSWORD)
        self.assert_not_signed_in()

    def test_stub_accounts_are_not_reachable_by_address(self) -> None:
        """Are stub accounts kept out of the candidate list?

        Stubs are placeholders for people who never signed up, so they have no
        usable password. This account is given one anyway, to check that
        they're excluded outright and not just by accident.
        """
        self.make_user("stub", "stub@example.com", stub_account=True)

        self.sign_in("stub@example.com", self.PASSWORD)
        self.assert_not_signed_in()

    def test_the_sign_in_page_asks_for_either_identifier(self) -> None:
        """Does the page tell people they can use their address?"""
        response = self.client.get(reverse("sign-in"))
        self.assertContains(response, "Username or email address")


class PasswordResetConfirmedEmailTest(AccountBuildingMixin, TestCase):
    """Tests that reset links only ever go to confirmed addresses.

    An unconfirmed address is one nobody has proven they own. Mailing a reset
    token to one lets somebody repoint their account at an address they don't
    control and have us deliver a working token to its owner.
    """

    def request_reset(self, email: str) -> HttpResponse:
        """POST the password reset form.

        Args:
            email: The address to request a reset for.

        Returns:
            The view's response.
        """
        return self.client.post(reverse("password_reset"), {"email": email})

    def reset_link_stem(self) -> str:
        """Build the leading path of a reset link, minus its token.

        Derived from the URLconf rather than written out, so the assertions
        below follow the route if it ever moves.

        Returns:
            The path a reset link starts with.
        """
        return reverse(
            "confirm_password",
            kwargs={"uidb64": "UID", "token": "TOKEN"},
        ).split("UID")[0]

    def assert_reset_link_sent(self) -> None:
        """Assert exactly one mail went out and it carries a reset token."""
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.reset_link_stem(), mail.outbox[0].body)

    def assert_one_email_without_reset_link(self) -> str:
        """Assert exactly one mail went out and carries no reset token.

        Returns:
            The body of that mail, for further assertions.
        """
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertNotIn(self.reset_link_stem(), body)
        return body

    def test_confirmed_address_gets_a_reset_link(self) -> None:
        """Does the ordinary case still work?"""
        self.make_user("alice", "alice@example.com")
        self.request_reset("alice@example.com")
        self.assert_reset_link_sent()

    def test_unconfirmed_address_gets_no_reset_link(self) -> None:
        """Is an unconfirmed account pointed at confirmation instead?"""
        self.make_user("bob", "bob@example.com", email_confirmed=False)
        self.request_reset("bob@example.com")
        body = self.assert_one_email_without_reset_link()
        self.assertIn(reverse("email_confirmation_request"), body)

    def test_repointed_address_cannot_be_reset(self) -> None:
        """Can somebody mail a reset token to an address they don't own?

        This is the attack the confirmed-only rule exists for: point an
        account at a victim's address, ask for a reset, and let the victim
        take over the account — leaving its API token in the original owner's
        hands. Changing an address clears email_confirmed, so the request must
        not produce a reset link.
        """
        attacker = self.make_user("attacker", "attacker@example.com")
        # Repoint the address the way view_settings does.
        attacker.email = "victim@example.com"
        attacker.save()
        profile = attacker.profile
        profile.email_confirmed = False
        profile.save()

        self.request_reset("victim@example.com")
        self.assert_one_email_without_reset_link()

    def test_a_repointed_address_cannot_ride_along_with_the_owner(
        self,
    ) -> None:
        """When the address's owner has an account of their own, does the reset reach only theirs?

        The nastier version of the attack above. Here the request does produce
        a reset link, legitimately, for the victim's own account — so "no link
        was sent" proves nothing, and the check has to be which account the
        link opens. Get that wrong and the victim is handed the attacker's
        account by way of a mail they were right to trust.
        """
        shared = "victim@example.com"
        victim = self.make_user("victim", shared)
        attacker = self.make_user("attacker", "attacker@example.com")
        # Repoint the address the way view_settings does.
        attacker.email = shared
        attacker.save()
        profile = attacker.profile
        profile.email_confirmed = False
        profile.save()

        self.request_reset(shared)

        self.assert_reset_link_sent()
        body = mail.outbox[0].body
        self.assertIn(urlsafe_base64_encode(force_bytes(victim.pk)), body)
        self.assertNotIn(urlsafe_base64_encode(force_bytes(attacker.pk)), body)

    def test_unknown_address_still_gets_no_account_found(self) -> None:
        """Is the pre-existing behavior for strangers unchanged?"""
        self.request_reset("nobody@example.com")
        body = self.assert_one_email_without_reset_link()
        self.assertIn(reverse("register"), body)

    def test_stub_accounts_get_no_reset_link(self) -> None:
        """Are stubs left out, as they were before?

        They have no usable password, so a reset would be meaningless.
        """
        self.make_user("stub", "stub@example.com", stub_account=True)
        User.objects.filter(username="stub").update(password="")
        self.request_reset("stub@example.com")
        self.assert_one_email_without_reset_link()

    def test_matching_is_case_insensitive(self) -> None:
        """Does a differently-cased address still find the account?

        The lookup folds both sides in SQL so it can use the
        auth_user_email_lower_idx index, so this guards the folding.
        """
        self.make_user("carol", "carol@example.com")
        self.request_reset("CAROL@Example.COM")
        self.assert_reset_link_sent()

    def test_the_response_never_reveals_which_case_applied(self) -> None:
        """Do all three outcomes look the same to the browser?

        Otherwise the form becomes a way to test whether an address has an
        account, and whether that account is confirmed.
        """
        self.make_user("dave", "dave@example.com")
        self.make_user("erin", "erin@example.com", email_confirmed=False)
        responses = []
        for address in (
            "dave@example.com",
            "erin@example.com",
            "nobody@example.com",
        ):
            with self.subTest(address=address):
                mail.outbox.clear()
                response = self.request_reset(address)
                responses.append(
                    (response.status_code, response.headers.get("Location"))
                )
                # Every case sends exactly one email, so send volume doesn't
                # distinguish them either.
                self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(set(responses)), 1)


class PasswordConfirmFormTest(TestCase):
    """Tests for the re-prompt guard on irreversible account operations."""

    def setUp(self) -> None:
        self.factory = RequestFactory()

    def confirm(self, user: User, password: str) -> PasswordConfirmForm:
        """Submit the guard as the given user.

        Args:
            user: The signed-in account being re-prompted.
            password: The password they typed.

        Returns:
            The bound form.
        """
        request = self.factory.post("/")
        request.user = user
        form = PasswordConfirmForm(
            request=request, data={"password": password}
        )
        form.is_valid()
        return form

    def test_the_right_password_passes(self) -> None:
        """Does the guard still let the account's owner through?"""
        user = UserProfileWithParentsFactory.create(
            user__username="taylor",
            user__password=make_password("a-good-password"),
        ).user

        self.assertTrue(self.confirm(user, "a-good-password").is_valid())

    def test_the_wrong_password_fails(self) -> None:
        """Does a wrong password still fail?"""
        user = UserProfileWithParentsFactory.create(
            user__username="taylor",
            user__password=make_password("a-good-password"),
        ).user

        self.assertFalse(self.confirm(user, "a-guess").is_valid())

    def test_another_persons_password_does_not_pass(self) -> None:
        """Can somebody whose username is another person's email address clear the guard with that person's password?

        They must not be able to. The guard re-prompts for *this* account, so
        it doesn't matter that authenticate() also resolves addresses.
        """
        UserProfileWithParentsFactory.create(
            user__username="victim",
            user__email="victim@example.com",
            user__password=make_password("victim-password"),
        )
        shadow = UserProfileWithParentsFactory.create(
            user__username="victim@example.com",
            user__email="shadow@example.com",
            user__password=make_password("shadow-password"),
        ).user

        self.assertFalse(self.confirm(shadow, "victim-password").is_valid())
        self.assertTrue(self.confirm(shadow, "shadow-password").is_valid())


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            # Unique LOCATION so this cache is its own LocMemCache instance,
            # not shared with the default unnamed one.
            "LOCATION": "failed-sign-in-throttle-test",
        },
    },
)
class FailedSignInThrottleTest(TestCase):
    """Tests for the per-account throttle on failed sign-ins.

    The view's decorators are no-ops under test (see cl.lib.ratelimiter), so
    these exercise the form-level throttle, which is where the per-account
    counting happens.

    Why the cache override: the project test runner defaults to ``--parallel=N``
    (cl/tests/runner.py), and every parallel worker shares the same Redis.
    ``RestartRateLimitMixin.tearDownClass`` runs ``DEL :1:rl:*``, which covers
    these counters, so a sibling worker tearing down its class mid-test would
    reset the count out from under us. A process-local LocMemCache isolates us
    from sibling workers.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create(
            user__username="throttled-user",
            user__password=make_password("a-good-password"),
        ).user
        cls.other_user = UserProfileWithParentsFactory.create(
            user__username="bystander",
            user__password=make_password("a-good-password"),
        ).user

    def setUp(self) -> None:
        self.sign_in_url = reverse("sign-in")
        # The overridden cache is process-local but still outlives a single
        # test, so start each one from an empty count.
        django_cache.clear()

    def sign_in(
        self, identifier: str, password: str, ip: str = "192.0.2.1"
    ) -> HttpResponse:
        """POST the sign-in form, claiming the given IP via CloudFront's header."""
        return self.client.post(
            self.sign_in_url,
            {"username": identifier, "password": password},
            headers={"cloudfront-viewer-address": f"{ip}:12345"},
        )

    def get_failure_count(self, identifier: str) -> int:
        """Read an identifier's current failed sign-in count.

        Args:
            identifier: The identifier to look up.

        Returns:
            The number of failures counted against it.
        """
        return get_ratelimit_cache().get(make_failed_login_key(identifier), 0)

    def test_repeated_failures_throttle_the_account(self) -> None:
        """Do repeated failures against one account get throttled, even when each attempt comes from a different IP?"""
        first_failure = self.sign_in(
            self.user.username, "wrong-password", ip="198.51.100.1"
        )
        for i in range(FAILED_LOGIN_LIMIT - 1):
            self.sign_in(
                self.user.username, "wrong-password", ip=f"198.51.100.{i + 2}"
            )

        # The password is right this time, but the account is throttled, so it
        # gets refused — and refused with the very same error a wrong password
        # got, so nothing about the response says "you found a live account."
        throttled = self.sign_in(
            self.user.username, "a-good-password", ip="203.0.113.9"
        )
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(throttled.status_code, first_failure.status_code)
        self.assertEqual(
            throttled.context["form"].errors,
            first_failure.context["form"].errors,
        )

    def test_a_successful_sign_in_resets_the_counter(self) -> None:
        """Does signing in wipe the slate, so that fumbling a password, getting it right, then fumbling again doesn't add up to a throttle?"""
        for _ in range(FAILED_LOGIN_LIMIT - 1):
            self.sign_in(self.user.username, "wrong-password")
        self.assertEqual(
            self.get_failure_count(self.user.username), FAILED_LOGIN_LIMIT - 1
        )

        self.sign_in(self.user.username, "a-good-password")
        self.assertIn("_auth_user_id", self.client.session)
        self.assertEqual(self.get_failure_count(self.user.username), 0)

        # A second run of fumbles starts from scratch rather than tipping over.
        self.client.logout()
        for _ in range(FAILED_LOGIN_LIMIT - 1):
            self.sign_in(self.user.username, "wrong-password")
        self.sign_in(self.user.username, "a-good-password")
        self.assertIn("_auth_user_id", self.client.session)

    def test_the_throttle_is_scoped_to_one_identifier(self) -> None:
        """Does throttling one account leave everybody else alone?"""
        for _ in range(FAILED_LOGIN_LIMIT):
            self.sign_in(self.user.username, "wrong-password")

        self.sign_in(self.other_user.username, "a-good-password")
        self.assertIn("_auth_user_id", self.client.session)

    def test_identifiers_with_no_account_are_counted(self) -> None:
        """Are attempts against addresses that don't exist counted too?

        They must be. If only real accounts were counted, getting throttled
        would itself prove an account existed.
        """
        nobody = "nobody@example.com"
        for _ in range(FAILED_LOGIN_LIMIT):
            self.sign_in(nobody, "wrong-password")

        self.assertGreaterEqual(
            self.get_failure_count(nobody), FAILED_LOGIN_LIMIT
        )

    def test_case_and_whitespace_variants_share_a_counter(self) -> None:
        """Can an attacker get a fresh counter by shifting the case of the identifier or padding it with whitespace?"""
        for _ in range(FAILED_LOGIN_LIMIT):
            self.sign_in(self.user.username.upper(), "wrong-password")

        self.assertGreaterEqual(
            self.get_failure_count(f"  {self.user.username}  "),
            FAILED_LOGIN_LIMIT,
        )

    def test_guessing_on_does_not_extend_the_window(self) -> None:
        """Can somebody hold an account's owner out by continuing to guess?

        They must not be able to. The window is anchored to the first attempt in
        it, so guesses made while over the limit raise the count but leave the
        expiry alone, and the block lifts when it always would have.
        """
        start = now()
        with time_machine.travel(start, tick=False) as traveller:
            for _ in range(FAILED_LOGIN_LIMIT):
                self.sign_in(self.user.username, "wrong-password")
            self.sign_in(self.user.username, "a-good-password")
            self.assertNotIn("_auth_user_id", self.client.session)

            # Keep hammering for the rest of the window.
            for second in range(60, FAILED_LOGIN_WINDOW, 60):
                traveller.move_to(start + timedelta(seconds=second))
                self.sign_in(self.user.username, "wrong-password")

            # The window ends where it began pointing, not where the last guess
            # would have put it.
            traveller.move_to(
                start + timedelta(seconds=FAILED_LOGIN_WINDOW + 1)
            )
            self.sign_in(self.user.username, "a-good-password")
            self.assertIn("_auth_user_id", self.client.session)


class AlertsPageMembershipNudgeTest(TestCase):
    """Non-members are offered more alerts on their profile's alerts pages."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create().user
        AlertFactory(user=cls.user)
        DocketAlertWithParentsFactory(user=cls.user)

    def setUp(self) -> None:
        self.client.force_login(self.user)

    def test_non_member_is_offered_more_alerts(self) -> None:
        """Both alert pages mention what members get and link to join."""
        expected = {
            "profile_search_alerts": "Members get more search alerts",
            "profile_docket_alerts": "Members get unlimited docket alerts",
        }
        for viewname, nudge in expected.items():
            with self.subTest(viewname=viewname):
                response = self.client.get(reverse(viewname))
                self.assertContains(response, nudge)
                self.assertContains(response, ">Join FLP</a>")

    def test_member_is_not_offered_more_alerts(self) -> None:
        """Members already get the benefit, so don't ask them to join."""
        NeonMembershipFactory(user=self.user)
        for viewname in ("profile_search_alerts", "profile_docket_alerts"):
            with self.subTest(viewname=viewname):
                response = self.client.get(reverse(viewname))
                self.assertNotContains(response, "Members get")

    def test_member_is_thanked_on_docket_alerts_page(self) -> None:
        """Members see a thank-you where non-members see the nudge."""
        NeonMembershipFactory(user=self.user)
        response = self.client.get(reverse("profile_docket_alerts"))
        self.assertContains(
            response, "As a member you get unlimited docket alerts. Thanks!"
        )


@override_settings(WAFFLE_CACHE_PREFIX="MembershipHeaderLinkTest")
class MembershipHeaderLinkTest(TestCase):
    """The header's donate slot should make sense for members and non-members."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create().user
        cls.url = reverse("help_home")

    def test_anonymous_user_sees_join_flp(self) -> None:
        """Anonymous visitors are invited to join."""
        response = self.client.get(self.url)
        self.assertContains(response, "Join FLP")

    def test_non_member_sees_join_flp(self) -> None:
        """Signed-in users without a membership are still invited to join."""
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, "Join FLP")

    def test_active_member_sees_membership_link(self) -> None:
        """Members get a link to their membership page, not a join button."""
        NeonMembershipFactory(user=self.user)
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertNotContains(response, "Join FLP")
        self.assertContains(response, "&nbsp;Membership</a>")

    def test_lapsed_member_sees_join_flp(self) -> None:
        """A membership that is no longer active shouldn't hide the join link."""
        NeonMembershipFactory(
            user=self.user, payment_status=MembershipPaymentStatus.FAILED
        )
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, "Join FLP")


@patch.object(
    UserProfile, "total_api_usage", new_callable=PropertyMock, return_value=7
)
class DataExportTest(TestCase):
    """Tests for build_user_data_export."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create(
            user__username="exporter",
            employer="Exporter LLP",
            notes="Staff-only remark",
        ).user
        cls.other_user = UserProfileWithParentsFactory.create().user
        cls.docket = DocketFactory.create()

        AlertFactory.create(
            user=cls.user, name="My alert", secret_key="alertsecret"
        )
        AlertFactory.create(user=cls.other_user, name="Not mine")
        DocketAlertWithParentsFactory.create(
            user=cls.user, docket=cls.docket, secret_key="docketsecret"
        )
        NoteFactory.create(user=cls.user, name="My note")
        tag = UserTagFactory.create(user=cls.user, name="my-tag")
        tag.dockets.add(cls.docket)
        PrayerFactory.create(user=cls.user)
        VisualizationFactory.create(user=cls.user, title="My map")
        NeonMembershipFactory.create(user=cls.user)
        SearchQuery.objects.create(
            user=cls.user,
            get_params="q=foo",
            query_time_ms=5,
            hit_cache=False,
            failed=False,
            source=SearchQuery.WEBSITE,
            engine=SearchQuery.ELASTICSEARCH,
        )

    def test_exports_each_kind_of_data(self, mock_usage: MagicMock) -> None:
        """Does each section hold the user's rows as stored?"""
        export = build_user_data_export(self.user)

        expected_counts = {
            "search_alerts": 1,
            "docket_alerts": 1,
            "notes": 1,
            "tags": 1,
            "tagged_dockets": 1,
            "prayers": 1,
            "visualizations": 1,
            "search_history": 1,
        }
        for section, count in expected_counts.items():
            with self.subTest(section=section):
                self.assertEqual(len(export[section]), count)

        self.assertEqual(export["user"]["fields"]["username"], "exporter")
        self.assertEqual(
            export["profile"]["fields"]["employer"], "Exporter LLP"
        )
        self.assertEqual(
            export["membership"]["model"], "donate.neonmembership"
        )
        self.assertEqual(
            export["docket_alerts"][0]["fields"]["docket"], self.docket.pk
        )
        self.assertEqual(
            export["tagged_dockets"][0]["fields"]["docket"], self.docket.pk
        )
        self.assertEqual(export["total_api_requests"], 7)

    def test_leaves_out_excluded_fields(self, mock_usage: MagicMock) -> None:
        """Are credentials, staff fields and links to the user left out?"""
        export = build_user_data_export(self.user)

        excluded = [
            (export["user"], "password"),
            (export["user"], "is_staff"),
            (export["profile"], "notes"),
            (export["profile"], "user"),
            (export["search_alerts"][0], "secret_key"),
            (export["search_alerts"][0], "user"),
            (export["docket_alerts"][0], "secret_key"),
        ]
        for row, field in excluded:
            with self.subTest(model=row["model"], field=field):
                self.assertNotIn(field, row["fields"])

    def test_leaves_out_other_users(self, mock_usage: MagicMock) -> None:
        """Are other people's rows kept out of the export?"""
        content = json.dumps(
            build_user_data_export(self.user), cls=DjangoJSONEncoder
        )

        self.assertNotIn("Not mine", content)

    def test_empty_account(self, mock_usage: MagicMock) -> None:
        """Does an account with no saved items export empty sections?"""
        export = build_user_data_export(self.other_user)

        self.assertIsNone(export["membership"])
        self.assertEqual(export["docket_alerts"], [])
        self.assertEqual(export["tagged_dockets"], [])
        self.assertEqual(export["search_history"], [])


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            # Process-local, so parallel workers can't reset or share the
            # daily export counter mid-test.
            "LOCATION": "take-out-view-test",
        },
    },
)
@patch.object(
    UserProfile, "total_api_usage", new_callable=PropertyMock, return_value=0
)
class TakeOutViewTest(TestCase):
    """Tests for the take_out view."""

    PASSWORD = "a-good-password"

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory.create(
            user__username="taker",
            user__password=make_password(cls.PASSWORD),
        ).user

    def setUp(self) -> None:
        django_cache.clear()
        self.client.force_login(self.user)

    def download(self, password: str) -> HttpResponse:
        """POST the export form with the given password."""
        return self.client.post(reverse("take_out"), {"password": password})

    def test_downloads_export(self, mock_usage: MagicMock) -> None:
        """Does the right password download the user's data?"""
        response = self.download(self.PASSWORD)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("attachment;", response["Content-Disposition"])
        export = json.loads(response.content)
        self.assertEqual(export["user"]["fields"]["username"], "taker")

    def test_wrong_password_shows_error(self, mock_usage: MagicMock) -> None:
        """Does a wrong password show the form again, without using up the day?"""
        response = self.download("wrong")

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, "Your password was invalid.")
        self.assertNotIn("Content-Disposition", response)
        self.assertEqual(
            self.download(self.PASSWORD).status_code, HTTPStatus.OK
        )

    def test_one_export_per_day(self, mock_usage: MagicMock) -> None:
        """Is a second export within a day refused with a helpful message?"""
        self.assertEqual(
            self.download(self.PASSWORD).status_code, HTTPStatus.OK
        )

        with time_machine.travel(now() + timedelta(hours=23), tick=False):
            response = self.download(self.PASSWORD)
        self.assertEqual(response.status_code, HTTPStatus.TOO_MANY_REQUESTS)
        self.assertContains(
            response,
            "Please try again 24 hours after your last download.",
            status_code=HTTPStatus.TOO_MANY_REQUESTS,
        )
        self.assertNotIn("Content-Disposition", response)

    def test_refused_export_skips_building(
        self, mock_usage: MagicMock
    ) -> None:
        """Is a second export refused without building the file again?"""
        self.assertEqual(
            self.download(self.PASSWORD).status_code, HTTPStatus.OK
        )

        with patch("cl.users.views.build_user_data_export") as mock_build:
            response = self.download(self.PASSWORD)

        self.assertEqual(response.status_code, HTTPStatus.TOO_MANY_REQUESTS)
        mock_build.assert_not_called()

    def test_claim_refuses_when_check_misses(
        self, mock_usage: MagicMock
    ) -> None:
        """Does the claim still refuse an export the quick check let through?

        Two requests at once can both pass the check; only one may export.
        """
        self.assertEqual(
            self.download(self.PASSWORD).status_code, HTTPStatus.OK
        )

        with patch("cl.users.views.had_recent_export", return_value=False):
            response = self.download(self.PASSWORD)

        self.assertEqual(response.status_code, HTTPStatus.TOO_MANY_REQUESTS)
        self.assertNotIn("Content-Disposition", response)

    def test_failed_export_allows_retry(self, mock_usage: MagicMock) -> None:
        """Can the user try again after an error while building the export?"""
        mock_usage.side_effect = RedisConnectionError

        with self.assertRaises(RedisConnectionError):
            self.download(self.PASSWORD)

        mock_usage.side_effect = None
        self.assertEqual(
            self.download(self.PASSWORD).status_code, HTTPStatus.OK
        )

    def test_requires_login(self, mock_usage: MagicMock) -> None:
        """Are anonymous users sent to sign in instead of getting data?"""
        self.client.logout()

        response = self.download(self.PASSWORD)

        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        self.assertIn(reverse("sign-in"), response["Location"])


class MembershipPageTest(TestCase):
    """Tests for the profile's Membership page."""

    def test_page_follows_membership_state(self) -> None:
        """The page offers join, upgrade or renew, and words the term to match."""
        user = UserProfileWithParentsFactory.create().user
        self.client.force_login(user)
        url = reverse("profile_your_support")
        now = datetime(2026, 11, 15, 12, tzinfo=UTC)

        with time_machine.travel(now, tick=False):
            with self.subTest(state="none"):
                response = self.client.get(url)
                self.assertContains(response, "Become a Member")

            membership = NeonMembershipFactory(
                user=user,
                level=NeonMembershipLevel.TIER_2,
                termination_date=now + timedelta(days=60),
            )
            with self.subTest(state="active"):
                response = self.client.get(url)
                self.assertContains(response, "Upgrade Membership")
                self.assertContains(response, "<dt>Term ends</dt>")
                self.assertContains(response, "at 4:00 AM PST")

            membership.termination_date = now - timedelta(days=60)
            membership.save()
            with self.subTest(state="lapsed"):
                response = self.client.get(url)
                self.assertContains(response, "Renew Your Membership")
                self.assertContains(response, "<dt>Term ended</dt>")


@override_settings(TIME_ZONE="America/Los_Angeles")
class DocketAlertRowsTest(SimpleTestCase):
    """build_docket_alert_rows turns docket alerts into display-ready rows."""

    def make_alert(
        self, date_last_hit: datetime | None = None, **docket_fields: Any
    ) -> DocketAlert:
        """Builds an unsaved alert on an unsaved docket.

        Docket fields default to a complete docket; pass any of them to
        override it.
        """
        docket = DocketFactory.build(
            **{
                "pk": 42,
                "slug": "united-states-v-trump",
                "case_name": "United States v. Trump",
                "court": CourtFactory.build(short_name="D.D.C."),
                "docket_number": "1:23-cr-00257",
                "date_filed": date(2023, 8, 1),
                **docket_fields,
            }
        )
        return DocketAlertFactory.build(
            docket=docket, date_last_hit=date_last_hit
        )

    def test_row_has_display_ready_values(self) -> None:
        """Display fields are strings ready to print, in the site's formats."""
        # 03:28 UTC on Dec. 13 is still Dec. 12 in Los Angeles, which shows
        # the hit is converted to local time before it's formatted.
        alert = self.make_alert(
            date_last_hit=datetime(2024, 12, 13, 3, 28, tzinfo=UTC)
        )

        rows = build_docket_alert_rows([alert])

        docket_url = reverse("view_docket", args=[42, "united-states-v-trump"])
        self.assertEqual(
            rows,
            [
                {
                    "case_name": "United States v. Trump",
                    "date_filed": "Aug. 1, 2023",
                    "docket_pk": 42,
                    "docket_number": "1:23-cr-00257",
                    "court": "D.D.C.",
                    "last_hit": "Dec. 12, 2024, 7:28 p.m.",
                    "url": f"{docket_url}?order_by=desc",
                }
            ],
        )

    def test_missing_values_fall_back(self) -> None:
        """Empty values show a fallback instead of a blank cell."""
        cases = [
            ("date_filed", {"date_filed": None}, "Not provided"),
            ("docket_number", {"docket_number": None}, "Not provided"),
            ("last_hit", {}, "Never"),
        ]
        for field, docket_fields, expected in cases:
            with self.subTest(field=field):
                alert = self.make_alert(**docket_fields)

                row = build_docket_alert_rows([alert])[0]

                self.assertEqual(row[field], expected)

    def test_rows_keep_the_given_order(self) -> None:
        """One row per alert, in the order the caller sorted them."""
        alerts = [
            self.make_alert(pk=1, case_name="Zebra v. Apple"),
            self.make_alert(pk=2, case_name="Apple v. Zebra"),
        ]

        rows = build_docket_alert_rows(alerts)

        self.assertEqual(
            [row["case_name"] for row in rows],
            ["Zebra v. Apple", "Apple v. Zebra"],
        )

    def test_no_alerts_give_no_rows(self) -> None:
        """An empty list in gives an empty list out."""
        self.assertEqual(build_docket_alert_rows([]), [])


class AlertsTabsTest(SimpleTestCase):
    """build_alerts_tabs lists the tabs of the user's alerts pages."""

    def test_tabs_link_to_the_alerts_pages_in_display_order(self) -> None:
        """Search Alerts comes first, then Docket Alerts, each with its page."""
        self.assertEqual(
            build_alerts_tabs(),
            [
                {
                    "key": "search_alerts",
                    "label": "Search Alerts",
                    "url": reverse("profile_search_alerts"),
                    "icon": "magnifier",
                },
                {
                    "key": "docket_alerts",
                    "label": "Docket Alerts",
                    "url": reverse("profile_docket_alerts"),
                    "icon": "file_text",
                },
            ],
        )


class AlertsViewsContextTest(TestCase):
    """The alerts views pass what the v2 alerts page needs."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = UserProfileWithParentsFactory().user

    def setUp(self) -> None:
        self.client.login(username=self.user.username, password="password")

    def test_alerts_pages_pass_tabs_with_their_own_tab_current(self) -> None:
        """Each page gets the tabs, and its `page` is the key of its own tab."""
        for viewname in ("profile_search_alerts", "profile_docket_alerts"):
            with self.subTest(viewname=viewname):
                response = self.client.get(reverse(viewname))

                tabs = response.context["tabs"]
                self.assertEqual(tabs, build_alerts_tabs())
                own_tab = next(
                    tab for tab in tabs if tab["url"] == reverse(viewname)
                )
                self.assertEqual(own_tab["key"], response.context["page"])

    def test_docket_alerts_rows_follow_the_sorted_alerts(self) -> None:
        """There's one row per listed alert, in the page's sort order."""
        DocketAlertWithParentsFactory.create_batch(2, user=self.user)

        response = self.client.get(reverse("profile_docket_alerts"))

        self.assertEqual(
            [
                row["case_name"]
                for row in response.context["docket_alerts_rows"]
            ],
            [
                alert.docket.case_name
                for alert in response.context["docket_alerts"]
            ],
        )

    def test_docket_alerts_ties_follow_the_sort_direction_by_pk(self) -> None:
        """Alerts with the same last hit are ordered by pk, in the sort's direction."""
        alerts = DocketAlertWithParentsFactory.create_batch(3, user=self.user)
        pks = sorted(alert.pk for alert in alerts)

        for order_by, expected in (("", pks[::-1]), ("hit", pks)):
            with self.subTest(order_by=order_by):
                response = self.client.get(
                    reverse("profile_docket_alerts"),
                    query_params={"order_by": order_by},
                )

                self.assertEqual(
                    [alert.pk for alert in response.context["docket_alerts"]],
                    expected,
                )

    def test_docket_alerts_queries_do_not_grow_with_alerts(self) -> None:
        """Dockets and courts load with the alerts, not once per row."""
        url = reverse("profile_docket_alerts")
        DocketAlertWithParentsFactory(user=self.user)
        # The first request fills caches (session, flags) that later ones
        # reuse, so it isn't measured.
        self.client.get(url)

        with CaptureQueriesContext(connection) as one_alert:
            self.client.get(url)
        DocketAlertWithParentsFactory.create_batch(3, user=self.user)
        with CaptureQueriesContext(connection) as four_alerts:
            self.client.get(url)

        self.assertEqual(len(four_alerts), len(one_alert))


class DevToolsTabsTest(SimpleTestCase):
    """build_dev_tools_tabs lists the tabs of the user's Developer Tools pages."""

    def test_tabs_link_to_the_developer_tools_pages_in_display_order(
        self,
    ) -> None:
        """The four tabs come in order, each with its page and icon."""
        self.assertEqual(
            build_dev_tools_tabs(),
            [
                {
                    "key": "api_info",
                    "label": "API Documentation",
                    "url": reverse("view_api"),
                    "icon": "file_cloud",
                },
                {
                    "key": "api_token",
                    "label": "Your API Token",
                    "url": reverse("view_api_token"),
                    "icon": "key_outline",
                },
                {
                    "key": "api_usage",
                    "label": "API Usage",
                    "url": reverse("view_api_usage"),
                    "icon": "pie_chart",
                },
                {
                    "key": "api_webhooks",
                    "label": "Webhooks",
                    "url": reverse("view_webhooks"),
                    "icon": "plug",
                },
            ],
        )


class DevToolsViewsContextTest(TestCase):
    """The API views pass what the WIP Developer Tools page needs."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Creates the user whose Developer Tools pages are requested."""
        cls.user = UserProfileWithParentsFactory().user

    def setUp(self) -> None:
        """Logs the user in, since the API pages require it."""
        self.client.login(username=self.user.username, password="password")

    def test_api_pages_pass_tabs_with_their_own_tab_current(self) -> None:
        """Each page gets the tabs, and its `page` is the key of its own tab."""
        for viewname in ("view_api", "view_api_token", "view_api_usage"):
            with self.subTest(viewname=viewname):
                response = self.client.get(reverse(viewname))

                tabs = response.context["tabs"]
                self.assertEqual(tabs, build_dev_tools_tabs())
                own_tab = next(
                    tab for tab in tabs if tab["url"] == reverse(viewname)
                )
                self.assertEqual(own_tab["key"], response.context["page"])


class BulkEmailMixin(SimpleTestCase):
    """Uploads the example mailing and runs send_bulk_email against it.

    Based on SimpleTestCase so its setUp() and addCleanup() are typed and our
    test runner accepts it; mix it in ahead of one of our test classes.
    """

    slug = "alerts-change"

    def setUp(self) -> None:
        """Upload the example mailing to a temporary media volume."""
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        override = override_settings(MEDIA_ROOT=tmp.name)
        override.enable()
        self.addCleanup(override.disable)

        self.mailing_dir = Path(tmp.name) / MAILINGS_DIR / self.slug
        shutil.copytree(
            TEST_ASSETS_DIR / "bulk_email" / "example", self.mailing_dir
        )

    def write_template(self, content: str, suffix: str = "txt") -> None:
        """Upload one of the mailing's bodies.

        Args:
            content: The template's source.
            suffix: Which body to write, "txt" or "html".
        """
        (self.mailing_dir / f"message.{suffix}").write_text(content)

    def write_metadata(self, content: str) -> None:
        """Upload the mailing's metadata.yaml.

        Args:
            content: The YAML.
        """
        (self.mailing_dir / METADATA_FILE).write_text(content)

    def write_recipients(self, content: str) -> None:
        """Upload the mailing's recipients CSV.

        Args:
            content: The CSV's full contents, header row included.
        """
        (self.mailing_dir / RECIPIENTS_FILE).write_text(content)

    def sent_log(self) -> list[str]:
        """Return the addresses the command has logged as sent."""
        path = self.mailing_dir / SENT_LOG_FILE
        return path.read_text().split() if path.exists() else []

    def run_command(self, *args: str) -> str:
        """Run the command against the test mailing.

        Args:
            args: Extra arguments, such as ``--preview-to``.

        Returns:
            What the command wrote to stdout.
        """
        out = StringIO()
        call_command("send_bulk_email", self.slug, *args, stdout=out)
        return out.getvalue()

    def send(self, *args: str) -> str:
        """Do a dry run for the approval code, then send with it.

        Args:
            args: Extra arguments for the sending run, such as ``--limit``.

        Returns:
            What the sending run wrote to stdout.
        """
        code = self.run_command().rsplit("--approve ", 1)[1].strip()
        return self.run_command("--send", "--approve", code, *args)


class BulkEmailTest(BulkEmailMixin, SimpleTestCase):
    """The send_bulk_email command and the helpers behind it."""

    def test_dry_run_sends_nothing(self) -> None:
        """Does a run without --send only report what it would do?"""
        out = self.run_command()

        self.assertEqual(len(mail.outbox), 0)
        self.assertIn("2 to send.", out)
        self.assertIn("Hi Ada,", out)
        self.assertIn("sha256:", out)
        self.assertIn("--send --approve ", out)

    def test_sending_needs_the_current_approval_code(self) -> None:
        """Is --send refused without the code, or after a file changed?"""
        code = self.run_command().rsplit("--approve ", 1)[1].strip()
        runs = {
            "no code": lambda: self.run_command("--send"),
            "new subject": lambda: (
                self.write_metadata('subject: "Other"\n'),
                self.run_command("--send", "--approve", code),
            ),
            "new list": lambda: (
                self.write_recipients("email\ngrace@example.com\n"),
                self.run_command("--send", "--approve", code),
            ),
        }
        for case, run in runs.items():
            with self.subTest(case=case):
                with self.assertRaises(CommandError) as context:
                    run()
                self.assertIn(
                    "--approve doesn't match", str(context.exception)
                )
        self.assertEqual(len(mail.outbox), 0)

    def test_send_uses_the_metadata_and_row_variables(self) -> None:
        """Does the sent message match the mailing's metadata?"""
        self.send()

        self.assertEqual(len(mail.outbox), 2)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            "An important change to your CourtListener alerts",
        )
        self.assertEqual(
            message.from_email, "CourtListener <noreply@courtlistener.com>"
        )
        self.assertEqual(message.to, ["ada@example.com"])
        self.assertEqual(message.reply_to, ["support@free.law"])
        self.assertEqual(
            message.extra_headers["List-Unsubscribe"],
            "<mailto:support@free.law>",
        )
        self.assertEqual(
            message.extra_headers["X-Entity-Ref-ID"],
            f"bulk.email:{self.slug}:ada@example.com",
        )
        self.assertIn("Hi Ada,", message.body)
        self.assertIn("You have 3 alerts", message.body)
        self.assertNotIn("You have", mail.outbox[1].body)
        self.assertEqual(
            self.sent_log(), ["ada@example.com", "grace@example.com"]
        )

    def test_an_html_file_becomes_the_html_part(self) -> None:
        """Is the optional HTML template attached when it exists?"""
        self.send()

        text_body, html_body = get_email_body(mail.outbox[0].message())
        self.assertIn("Hi Ada,", text_body)
        self.assertIn("<p>Hi Ada,</p>", html_body)

    def test_a_mailing_without_an_html_file_is_text_only(self) -> None:
        """Is a text-only mailing sent without an HTML part?"""
        (self.mailing_dir / "message.html").unlink()

        self.send()

        _, html_body = get_email_body(mail.outbox[0].message())
        self.assertEqual(html_body, "")

    def test_invalid_and_duplicate_rows_are_dropped(self) -> None:
        """Are bad and repeated addresses logged instead of sent?"""
        self.write_recipients(
            "email,first_name\n"
            "ada@example.com,Ada\n"
            "ADA@example.com,Ada again\n"
            "not-an-address,Bob\n"
            "grace@example.com,Grace\n",
        )

        # Our test runner disables logging unless --enable-logging is
        # passed (see cl.tests.runner), so opt back in here.
        previous_level = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, previous_level)

        with self.assertLogs("cl.lib.command_utils", level="WARNING") as logs:
            self.send()

        self.assertEqual(
            [m.to[0] for m in mail.outbox],
            ["ada@example.com", "grace@example.com"],
        )
        self.assertIn("Row 3 repeats an earlier address.", logs.output[0])
        self.assertIn("Row 4 isn't a valid address.", logs.output[1])

    def test_a_second_run_only_sends_what_is_left(self) -> None:
        """Does the sent log stop a resumed run from sending twice?"""
        self.send("--limit", "1")
        self.assertEqual([m.to[0] for m in mail.outbox], ["ada@example.com"])

        out = self.send()

        self.assertEqual(
            [m.to[0] for m in mail.outbox],
            ["ada@example.com", "grace@example.com"],
        )
        self.assertIn("Sent 1 message(s); 0 suppressed", out)

    def test_a_failure_logs_only_what_was_sent(self) -> None:
        """Does a failure mid-run leave the failed address to be retried?"""
        backend = "django.core.mail.backends.locmem.EmailBackend.send_messages"
        with mock.patch(
            backend, side_effect=[1, ValueError("SES is unhappy")]
        ):
            with self.assertRaises(CommandError) as context:
                self.send()

        self.assertIn(
            "Sending to grace@example.com failed", str(context.exception)
        )
        self.assertEqual(self.sent_log(), ["ada@example.com"])

    def test_suppressed_messages_are_logged_but_not_counted_as_sent(
        self,
    ) -> None:
        """Are messages the backend drops or queues reported apart?"""
        # The backend returns 0 for a banned or backed-off address.
        backend = "django.core.mail.backends.locmem.EmailBackend.send_messages"
        with mock.patch(backend, side_effect=[1, 0]):
            out = self.send()

        self.assertIn("Sent 1 message(s); 1 suppressed or queued", out)
        self.assertEqual(
            self.sent_log(), ["ada@example.com", "grace@example.com"]
        )

    def test_a_blank_from_email_falls_back_to_the_default(self) -> None:
        """Does `from_email:` left empty use DEFAULT_FROM_EMAIL?"""
        self.write_metadata('subject: "Hi"\nfrom_email:\n')

        self.send()

        self.assertEqual(
            mail.outbox[0].from_email, settings.DEFAULT_FROM_EMAIL
        )

    def test_preview_goes_only_to_the_given_address(self) -> None:
        """Does --preview-to send one flagged copy and stop?"""
        out = self.run_command("--preview-to", "staff@free.law")

        self.assertEqual([m.to for m in mail.outbox], [["staff@free.law"]])
        self.assertTrue(mail.outbox[0].subject.startswith("[PREVIEW] "))
        self.assertIn("Hi Ada,", mail.outbox[0].body)
        self.assertIn("Previewed as ada@example.com", out)
        self.assertEqual(self.sent_log(), [])

    def test_invalid_mailings_are_refused(self) -> None:
        """Does a problem in the uploaded files stop the run up front?"""
        cases = [
            ('subject: "Hi"\nfrom: "nobody@free.law"\n', "Unknown key(s)"),
            ('reply_to: ["support@free.law"]\n', "doesn't set a subject"),
            (
                'subject: "Hi"\nfrom_email: "CourtListener"\n',
                "isn't a valid address",
            ),
            ('subject: "Line one\\nLine two"\n', "may not contain linefeed"),
            (
                'subject: "Hi"\nheaders:\n  List-Unsubscribe:\n',
                "These headers have no value: List-Unsubscribe",
            ),
        ]
        for content, error in cases:
            with self.subTest(error=error):
                self.write_metadata(content)
                with self.assertRaises(CommandError) as context:
                    self.run_command()
                self.assertIn(error, str(context.exception))

    def test_a_body_that_does_not_compile_is_refused(self) -> None:
        """Is a template syntax error caught before anything is sent?"""
        self.write_template("{% if %}\n")

        with self.assertRaises(CommandError) as context:
            self.run_command()

        self.assertIn("doesn't compile", str(context.exception))

    def test_the_csv_needs_an_email_column(self) -> None:
        """Is a recipients file without an email column refused?"""
        self.write_recipients("address,first_name\nada@example.com,Ada\n")

        with self.assertRaises(CommandError) as context:
            self.run_command()

        self.assertIn("needs a header row", str(context.exception))

    def test_the_slug_cannot_leave_the_mailings_directory(self) -> None:
        """Is a slug that looks like a path refused?"""
        out = StringIO()
        with self.assertRaises(CommandError) as context:
            call_command("send_bulk_email", "../secrets", stdout=out)

        self.assertIn("isn't a valid mailing name", str(context.exception))


@override_settings(
    EMAIL_BACKEND="cl.lib.email_backends.EmailBackend",
    BASE_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class BulkEmailBanTest(BulkEmailMixin, TestCase):
    """send_bulk_email through the real backend, which applies email bans."""

    def test_a_ban_stored_with_other_casing_still_applies(self) -> None:
        """Is a banned address skipped even when the CSV keeps its casing?"""
        # Bans are stored with the casing the address was sent with, and
        # looked up exactly, so the command must not lowercase it.
        EmailFlag.objects.create(
            email_address="Ada@Example.com", flag_type=FLAG_TYPES.BAN
        )
        self.write_recipients(
            "email,first_name\nAda@Example.com,Ada\ngrace@example.com,Grace\n"
        )

        out = self.send()

        self.assertEqual([m.to for m in mail.outbox], [["grace@example.com"]])
        self.assertIn("Sent 1 message(s); 1 suppressed or queued", out)
        self.assertEqual(
            self.sent_log(), ["ada@example.com", "grace@example.com"]
        )
